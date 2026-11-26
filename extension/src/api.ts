/** Minimal client for the To-md server: POST a multipart job and consume its SSE event stream. */

export interface JobEvent {
  type: string;
  [key: string]: unknown;
}

export async function runJob(
  serverUrl: string,
  path: "/jobs/convert" | "/jobs/modify",
  form: FormData,
  onEvent: (e: JobEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const res = await fetch(new URL(path, serverUrl), { method: "POST", body: form, signal });
  if (!res.ok || !res.body) {
    const detail = await res.text().catch(() => "");
    throw new Error(`server returned ${res.status}: ${detail}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
    let sep: number;
    while ((sep = buffer.indexOf("\n\n")) !== -1) {
      const frame = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      const data = frame
        .split("\n")
        .filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trimStart())
        .join("\n");
      if (data) onEvent(JSON.parse(data) as JobEvent);
    }
  }
}
