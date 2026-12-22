// Reuse the pinned upstream Responses fixture; never contact a live provider.
import {writeFileSync} from "node:fs";
import {pathToFileURL} from "node:url";

const [source, scenario, ready, evidence] = process.argv.slice(2);
const {startMockResponsesServer, textResponse} = await import(pathToFileURL(
  `${source}/src/__tests__/integration/mock-responses-server.ts`));
const mock = await startMockResponsesServer();
const quote = "Warning: Falling back from WebSockets to HTTPS transport. workspace routing discovery failed";
if (scenario === "transient") {
  mock.setErrorResponse({status: 503, body: {error: {type: "server_error", message: "fixture unavailable"}}});
} else if (scenario === "unknown") {
  mock.setErrorResponse({status: 400, body: {error: {type: "invalid_request_error", code: "model_not_found", message: "Model unavailable"}}});
} else if (scenario === "quoted") {
  mock.setResponseHandler(() => textResponse(`${quote}\nVERDICT: APPROVE`));
} else if (scenario === "rejected") {
  mock.setResponseHandler(() => textResponse("The plan omits the required answer.txt file.\nVERDICT: REJECT"));
} else {
  throw new Error("unknown fixture scenario");
}
writeFileSync(ready, JSON.stringify({baseUrl: mock.baseUrl}));
process.once("SIGTERM", async () => {
  writeFileSync(evidence, JSON.stringify({requests: mock.promptRequests, unexpected: mock.unexpectedRequests}));
  await mock.close();
});
