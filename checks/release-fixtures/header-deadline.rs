use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

#[tokio::test(start_paused = true)]
async fn delayed_first_poll_cannot_dispatch() {
    let started = Arc::new(AtomicBool::new(false));
    let deadline = tokio::time::Instant::now() + Duration::from_secs(1);
    let task = drive(async { panic!("late connection reached the service") }, started, deadline);
    tokio::time::advance(Duration::from_secs(2)).await;
    task.await;
}

#[tokio::test]
async fn first_header_budget_stops_at_dispatch() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let stop = CancellationToken::new();
    let budget = Duration::from_millis(300);
    let app = Router::new().route("/", axum::routing::get(move || async move {
        tokio::time::sleep(budget * 2).await;
        "finished"
    }));
    let server = tokio::spawn(serve(listener, app, stop.clone().cancelled_owned(), budget, budget));
    let mut peers = Vec::new();
    for input in ["", "PRI", "GET / HT", "GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"] {
        let mut peer = TcpStream::connect(address).await.unwrap();
        peer.write_all(input.as_bytes()).await.unwrap();
        peers.push(peer);
    }
    for (index, mut peer) in peers.into_iter().enumerate() {
        let mut response = Vec::new();
        let result = tokio::time::timeout(Duration::from_secs(4), peer.read_to_end(&mut response))
            .await.expect("connection remained open");
        if index == 3 {
            result.unwrap();
            assert!(response.starts_with(b"HTTP/1.1 200"));
            assert!(response.ends_with(b"finished"));
        } else {
            if let Err(err) = result {
                assert_eq!(err.kind(), std::io::ErrorKind::ConnectionReset);
            }
            assert!(!response.windows(8).any(|s| s == b"finished"));
        }
    }
    stop.cancel();
    server.await.unwrap();
}
