#!/usr/bin/env python3
"""Run the catalog's Bash checks on real simulator archives and Android ELF files."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

SKILLS = Path(__file__).resolve().parents[2] / 'skills'


def shell_block(skill, reference, marker):
    source = (SKILLS / skill / 'references' / reference).read_text()
    blocks = re.findall(r'^```bash\n(.*?)^```$', source, re.MULTILINE | re.DOTALL)
    block, = (text for text in blocks if marker in text)
    return block


class MobileArchives(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def tool(self, *args, source=None):
        return subprocess.run(args, cwd=self.root, text=True, input=source, check=True,
                              stdout=subprocess.PIPE, timeout=60).stdout

    def gate(self, block, **inputs):
        return subprocess.run(['bash', '-c', block], cwd=self.root, text=True,
                              env={**os.environ, **inputs}, capture_output=True, timeout=30)

    def test_apple_symbol_in_each_architecture(self):
        block = shell_block('rust-ios-build', 'packaging.md', 'lipo -archs')
        expected = self.root / 'required.txt'
        expected.write_text('_rs_version\n')
        for arch in ('arm64', 'x86_64'):
            for name in ('rs_version', 'other'):
                stem = f'{arch}-{name}'
                self.tool('xcrun', '--sdk', 'iphonesimulator', 'clang',
                          '-target', f'{arch}-apple-ios17.0-simulator', '-x', 'c',
                          '-c', '-', '-o', stem + '.o', source=f'int {name}(void) {{ return 1; }}')
                self.tool('xcrun', 'ar', 'rcs', stem + '.a', stem + '.o')

        for missing in (None, 'arm64', 'x86_64'):
            with self.subTest(missing=missing):
                archive = f'combined-{missing}.a'
                slices = [f'{arch}-{"other" if arch == missing else "rs_version"}.a'
                          for arch in ('arm64', 'x86_64')]
                self.tool('lipo', '-create', *slices, '-output', archive)
                self.assertEqual(set(self.tool('lipo', '-archs', archive).split()), {'arm64', 'x86_64'})
                result = self.gate(block, archive=archive, expected=expected.name)
                if missing is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f'{missing} missing symbols:\n_rs_version', result.stderr)

    def test_android_load_alignments(self):
        block = shell_block('rust-android-build', 'elf-verification.md', 'alignments=')
        ndk = Path(os.environ['NDK_BIN']).resolve()
        compiler = ndk / 'aarch64-linux-android28-clang'
        source = '__attribute__((aligned(65536))) int datum = 3; int get(void) { return datum; }'
        self.tool(compiler, '-x', 'c', '-fPIC', '-c', '-', '-o', 'input.o', source=source)
        for size in (16384, 4096, None):
            with self.subTest(size=size):
                path = 'input.o'
                if size is not None:
                    path = f'lib-{size}.so'
                    self.tool(compiler, '-shared', f'-Wl,-z,max-page-size={size}', 'input.o', '-o', path)
                headers = self.tool(ndk / 'llvm-readelf', '-lW', path)
                alignments = {int(line.split()[-1], 16) for line in headers.splitlines()
                              if line.lstrip().startswith('LOAD ')}
                result = self.gate(block, NDK_BIN=str(ndk), so=path)
                if size is None:
                    self.assertFalse(alignments)
                    self.assertNotEqual(result.returncode, 0)
                elif size == 16384:
                    self.assertTrue({16384, 65536} <= alignments)
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertTrue({4096, 65536} <= alignments)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('LOAD alignment 0x1000', result.stderr)


if __name__ == '__main__':
    unittest.main()
