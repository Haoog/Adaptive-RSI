//! One subscription per IPC command. Reconnect/backoff belongs to the UI so it
//! can refresh the snapshot or poll an older runtime while the stream is down.
use super::*;
use tauri::ipc::Channel;

const MAX_FRAME: usize = 32 * 1024;

#[derive(Default)]
struct Decoder {
    buffer: Vec<u8>,
}

impl Decoder {
    fn push(
        &mut self,
        chunk: &[u8],
        mut emit: impl FnMut(Value) -> Result<(), String>,
    ) -> Result<(), String> {
        for &byte in chunk {
            if self.buffer.len() >= MAX_FRAME {
                return Err("Oversized event".into());
            }
            self.buffer.push(byte);
            if byte != b'\n'
                || !(self.buffer.ends_with(b"\n\n") || self.buffer.ends_with(b"\r\n\r\n"))
            {
                continue;
            }
            let text = std::str::from_utf8(&self.buffer).map_err(|_| "Invalid event encoding")?;
            let mut event = "";
            let mut id = None;
            let mut data = Vec::new();
            for line in text.lines() {
                let Some((field, value)) = line.split_once(':') else {
                    continue;
                };
                let value = value.strip_prefix(' ').unwrap_or(value);
                match field {
                    "event" => event = value,
                    "id" => id = value.parse::<u64>().ok(),
                    "data" => data.push(value),
                    _ => {}
                }
            }
            if matches!(event, "snapshot" | "update" | "resync") {
                let payload: Value =
                    serde_json::from_str(&data.join("\n")).map_err(|_| "Invalid event data")?;
                if !payload.is_object()
                    || (event == "update" && (id.is_none() || id != payload["seq"].as_u64()))
                {
                    return Err("Invalid event cursor".into());
                }
                emit(json!({"event":event, "data":payload}))?;
            }
            self.buffer.clear();
        }
        Ok(())
    }
}

#[tauri::command]
pub(super) fn unsubscribe_events(state: tauri::State<RuntimeState>, request_id: String) {
    state.streams.cancel(&request_id);
}

#[tauri::command]
pub(super) async fn subscribe_events(
    app: tauri::AppHandle,
    project: String,
    since: Option<u64>,
    runtime_epoch: Option<String>,
    request_id: String,
    connection_generation: u64,
    on_event: Channel<Value>,
) -> Result<(), String> {
    listen(
        &app.state::<RuntimeState>(),
        project,
        since,
        runtime_epoch,
        request_id,
        connection_generation,
        |message| on_event.send(message).map_err(|_| "Channel closed".into()),
    )
    .await
}

async fn listen(
    state: &RuntimeState,
    project: String,
    since: Option<u64>,
    runtime_epoch: Option<String>,
    request_id: String,
    connection_generation: u64,
    mut emit: impl FnMut(Value) -> Result<(), String>,
) -> Result<(), String> {
    let lease = state.streams.lease(request_id, 8)?;
    let cancelled = || {
        lease.cancel.load(Ordering::SeqCst)
            || state.connection_generation.load(Ordering::SeqCst) != connection_generation
            || QUITTING.load(Ordering::SeqCst)
    };
    let subscription = async {
        // Never keep the rotation, connection or target lock across network I/O.
        // Only the async client is cloned. Dropping a blocking client can join its thread.
        let mut request = {
            let _rotation = state.transport.rotation.lock().await;
            let _gate = state.transport.gate.read().await;
            invalidate_exited_local(state);
            let target = state.target.lock().unwrap();
            let active = target.as_ref().ok_or("Runtime unavailable")?;
            if cancelled() {
                return Err("Subscription cancelled".to_owned());
            }
            let mut request = active
                .transport
                .0
                .get(format!("{}/api/events/stream", active.origin))
                .header("Accept", "text/event-stream")
                .header("Origin", &active.csrf_origin)
                .query(&[("project", &project)]);
            if let Some(cookie) = &active.cookie {
                request = request.header("Cookie", cookie);
            }
            request
        };
        if let Some(seq) = since {
            request = request.header("Last-Event-ID", seq.to_string());
        }
        if let Some(epoch) = runtime_epoch {
            request = request.query(&[("runtime_epoch", epoch)]);
        }
        let mut response = tokio::time::timeout(Duration::from_secs(10), request.send())
            .await
            .map_err(|_| "Stream connection timed out")?
            .map_err(|_| "Stream unavailable")?;
        if response.status() != reqwest::StatusCode::OK
            || response
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|x| x.to_str().ok())
                .and_then(|x| x.split(';').next())
                != Some("text/event-stream")
        {
            return Err("Stream unavailable".into());
        }
        let mut decoder = Decoder::default();
        loop {
            let bytes = tokio::time::timeout(Duration::from_secs(35), response.chunk())
                .await
                .map_err(|_| "Stream stalled")?
                .map_err(|_| "Stream interrupted")?
                .ok_or("Stream closed")?;
            decoder.push(&bytes, |message| {
                if cancelled() {
                    return Err("Subscription cancelled".into());
                }
                emit(message)
            })?;
        }
    };
    tokio::pin!(subscription);
    loop {
        if cancelled() {
            return Err("Subscription cancelled".into());
        }
        tokio::select! {
            result = &mut subscription => return result,
            _ = tokio::time::sleep(Duration::from_millis(25)) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fragmented_frames_ignore_comments_and_preserve_order() {
        let raw = "event: snapshot\r\ndata: {\"project\":\"刻度\"}\r\n\r\n: heartbeat\n\nid: 3\nevent: update\ndata: {\"seq\":3}\n\n";
        let mut events = Vec::new();
        let mut decoder = Decoder::default();
        for chunk in raw.as_bytes().chunks(2) {
            decoder
                .push(chunk, |value| {
                    events.push(value);
                    Ok(())
                })
                .unwrap();
        }
        assert_eq!(events.len(), 2);
        assert_eq!(events[0]["data"]["project"], "刻度");
        assert_eq!(events[1]["data"]["seq"], 3);
    }

    #[test]
    fn invalid_or_oversized_frame_never_reaches_channel() {
        assert!(Decoder::default()
            .push(b"id: 4\nevent: update\ndata: {\"seq\":5}\n\n", |_| panic!())
            .is_err());
        assert!(Decoder::default()
            .push(&[b'a'; MAX_FRAME + 1], |_| panic!())
            .is_err());
    }

    #[test]
    fn stream_leases_are_independent_and_cancel_before_or_after_admission() {
        let state = RuntimeState::default();
        state.streams.cancel("old");
        assert!(state.streams.lease("old".into(), 1).is_err());
        let lease = state.streams.lease("current".into(), 1).unwrap();
        assert!(state.streams.lease("another".into(), 1).is_err());
        assert_eq!(state.transport.active(), 0);
        state.streams.cancel_all();
        assert!(lease.cancel.load(Ordering::SeqCst));
        drop(lease);
        assert_eq!(state.streams.active(), 0);
    }

    #[tokio::test]
    async fn subscription_releases_all_locks_and_stops_while_waiting_for_bytes() {
        use std::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            let lines: Vec<_> = io::BufReader::new(&socket)
                .lines()
                .map(Result::unwrap)
                .take_while(|line| !line.is_empty())
                .collect();
            assert_eq!(
                lines[0],
                "GET /api/events/stream?project=p&runtime_epoch=abc HTTP/1.1"
            );
            for header in [
                "last-event-id: 8",
                "cookie: rsi=fixture",
                "origin: http://runtime.test",
            ] {
                assert!(lines.iter().any(|line| line.eq_ignore_ascii_case(header)));
            }
            socket.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nevent: snapshot\ndata: {\"latest_seq\":8}\n\n").unwrap();
            assert_eq!(socket.read(&mut [0_u8; 1]).unwrap(), 0);
        });
        let state = RuntimeState::default();
        let (client, transport) = tauri::async_runtime::spawn_blocking(transport::clients)
            .await
            .unwrap()
            .unwrap();
        *state.target.lock().unwrap() = Some(Connection {
            client,
            transport,
            origin,
            csrf_origin: "http://runtime.test".into(),
            cookie: Some("rsi=fixture".into()),
            csrf: "fixture".into(),
            name: "local".into(),
            owned: false,
        });
        let mut received = 0;
        let operation = listen(
            &state,
            "p".into(),
            Some(8),
            Some("abc".into()),
            "feed".into(),
            0,
            |event| {
                assert_eq!(event["data"]["latest_seq"], 8);
                assert!(state.target.try_lock().is_ok());
                assert!(state.transport.gate.try_write().is_ok());
                assert!(state.transport.rotation.try_lock().is_ok());
                received += 1;
                state.connection_generation.fetch_add(1, Ordering::SeqCst);
                state.streams.cancel_all();
                Ok(())
            },
        );
        let result = tokio::time::timeout(Duration::from_secs(2), operation)
            .await
            .unwrap();
        assert_eq!(result.unwrap_err(), "Subscription cancelled");
        assert_eq!(received, 1);
        assert_eq!(state.streams.active(), 0);
        // Let the current-thread runtime drive the HTTP connection to EOF.
        tokio::task::spawn_blocking(move || server.join().unwrap())
            .await
            .unwrap();
        tauri::async_runtime::spawn_blocking(move || drop(state))
            .await
            .unwrap();
    }
}
