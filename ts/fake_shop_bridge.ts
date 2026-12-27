// The script a fake shop's platform has our app's page load (src/mor/dev_vendors/shop.py),
// standing for Shopify's App Bridge: a `fetch` to the page's own origin that brings no
// Authorization gets a new session from the admin around the page, and is sent once more
// after a 401 that asks for it. Not ours in prod: real platforms ship their own.

{
  // The admin is served from where this script is.
  const admin = new URL((document.currentScript as HTMLScriptElement).src).origin;
  const plain = window.fetch.bind(window);
  const waiting = new Map<number, (token: string | null) => void>();
  let asked = 0;

  window.addEventListener("message", (event: MessageEvent<unknown>) => {
    if (event.source !== window.parent || event.origin !== admin) {
      return;
    }
    const answer = event.data as { number: number; token: string | null };
    waiting.get(answer.number)?.(answer.token);
    waiting.delete(answer.number);
  });

  const session = (): Promise<string | null> =>
    new Promise((resolve) => {
      asked += 1;
      waiting.set(asked, resolve);
      window.parent.postMessage({ ask: "session", number: asked }, admin);
    });

  const signed = async (request: Request): Promise<Response> => {
    const token = await session();
    const sent = new Request(request);
    if (token !== null) {
      sent.headers.set("Authorization", `Bearer ${token}`);
    }
    return plain(sent);
  };

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    const ours = new URL(request.url).origin === window.location.origin;
    if (!ours || request.headers.has("Authorization")) {
      return plain(request);
    }
    const again = request.clone();
    const answer = await signed(request);
    if (answer.status === 401 && answer.headers.get("Shop-Retry-Session") === "1") {
      return signed(again);
    }
    return answer;
  };
}
