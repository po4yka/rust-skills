#[test]
fn installed_cargo_matches_catalog_pin() {
    let actual = std::fs::read_to_string("sandbox-version.txt").expect("cargo --version output");
    let mut words = actual.split_whitespace();
    assert_eq!(words.next(), Some("cargo"));
    assert_eq!(
        words.next(),
        Some(include_str!("../expected-cargo-version.txt").trim())
    );
}
