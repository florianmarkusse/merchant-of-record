// The fake shop platform's admin (src/mor/dev_vendors/shop.py, `S/admin`), standing for
// a real one's own page: our app is in a frame, and gets a new session whenever the
// platform's script there (ts/fake_shop_bridge.ts) asks for one. Not ours in prod.

{
  const frame = document.getElementById("app") as HTMLIFrameElement;
  const appOrigin = new URL(frame.src).origin;

  window.addEventListener("message", (event: MessageEvent<unknown>) => {
    if (event.source !== frame.contentWindow || event.origin !== appOrigin) {
      return;
    }
    const asked = event.data as { ask: string; number: number };
    if (asked.ask !== "session") {
      return;
    }
    void (async (): Promise<void> => {
      const answer = await fetch(frame.dataset.open ?? "", {
        method: "POST",
        body: JSON.stringify({ person: "person-1" }),
      });
      // Refused once the shop removed the app: the app hears so from its own server.
      const token = answer.ok
        ? ((await answer.json()) as { session_token: string }).session_token
        : null;
      frame.contentWindow?.postMessage({ number: asked.number, token }, appOrigin);
    })();
  });
}
