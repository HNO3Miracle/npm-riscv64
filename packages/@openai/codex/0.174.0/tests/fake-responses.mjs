// A minimal Responses API server, so `codex exec` can be exercised without a network
// or a real model: it answers one turn with a fixed string. The test step asserts the
// string comes back, which proves the binary started, read its configuration, spoke the
// wire protocol and streamed a response.
//
// It speaks just enough of the protocol: response.created, the assistant item, a text
// delta, the item done, and response.completed with a token count. Nothing else is
// needed for a single turn.
import { createServer } from "node:http";

const port = Number(process.argv[2] || 8931);
const text = "offline-ok";

const event = (payload) =>
  `event: ${payload.type}\ndata: ${JSON.stringify(payload)}\n\n`;

const server = createServer((req, res) => {
  if (req.method !== "POST") {
    res.writeHead(200, { "content-type": "text/plain" }).end("ok");
    return;
  }
  req.resume();
  const id = "resp_fake_1";
  const body =
    event({ type: "response.created", response: { id } }) +
    event({
      type: "response.output_item.added",
      item: {
        type: "message",
        role: "assistant",
        id: "msg_1",
        content: [{ type: "output_text", text: "" }],
      },
    }) +
    event({ type: "response.output_text.delta", delta: text }) +
    event({
      type: "response.output_item.done",
      item: {
        type: "message",
        role: "assistant",
        id: "msg_1",
        content: [{ type: "output_text", text }],
      },
    }) +
    event({
      type: "response.completed",
      response: {
        id,
        usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2 },
      },
    });
  res.writeHead(200, {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    "content-length": Buffer.byteLength(body),
  });
  res.end(body);
});

server.listen(port, "127.0.0.1", () => {
  console.log(`fake responses server listening on 127.0.0.1:${port}`);
});
