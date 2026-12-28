// Our app in a shop's admin (src/mor/web/shop_layout.py): it opens the app, then puts
// each page the server renders in the place of `#page`. The platform's own script, loaded
// before this one, gives every request here the merchant's session. The page in view is
// `page` in the address, so a reload and the browser's Back lead to it.

export {}; // a module: its names stay out of the global scope

const base = document.body.dataset.base ?? "";
const FIRST = "products";
// Only a page of ours below `base`: no dot, no scheme and no query.
const PAGE = /^[a-z][a-z0-9_-]*(\/[a-z0-9_-]+)*$/;
const failures = document.querySelectorAll<HTMLElement>("[data-failure]");

// Whoever asked last is shown; an answer to an earlier request is dropped.
let latest = 0;

function wanted(): string {
  const page = new URLSearchParams(location.search).get("page") ?? FIRST;
  return PAGE.test(page) ? page : FIRST;
}

function pathOf(address: string): string {
  return new URL(address, location.href).pathname.slice(base.length + 1);
}

function addressOf(page: string): string {
  const params = new URLSearchParams(location.search);
  params.set("page", page);
  return `${location.pathname}?${params.toString()}`;
}

function clearFailures(): void {
  for (const failure of failures) {
    failure.hidden = true;
  }
}

function fail(error: string): void {
  let known = false;
  for (const failure of failures) {
    failure.hidden = failure.dataset.failure !== error;
    known ||= !failure.hidden;
  }
  if (!known) {
    fail("failed");
  }
}

async function documentOf(answer: Response): Promise<Document | null> {
  if (!(answer.headers.get("content-type") ?? "").startsWith("text/html")) {
    return null;
  }
  return new DOMParser().parseFromString(await answer.text(), "text/html");
}

/** Shows the page, and leads a screen reader and the keyboard to its heading. */
function show(fetched: Document): boolean {
  const fresh = fetched.getElementById("page");
  if (fresh === null) {
    return false;
  }
  document.getElementById("page")?.replaceWith(fresh);
  document.title = fetched.title;
  window.scrollTo(0, 0);
  fresh.querySelector("h1")?.focus();
  return true;
}

async function load(page: string): Promise<void> {
  latest += 1;
  const mine = latest;
  clearFailures();
  try {
    const fetched = await documentOf(await fetch(`${base}/${page}`));
    if (mine === latest && (fetched === null || !show(fetched))) {
      fail("failed");
    }
  } catch {
    if (mine === latest) {
      fail("failed");
    }
  }
}

/** Why the form was refused, above it; what was typed stays. */
function refuse(form: HTMLFormElement, fetched: Document): void {
  const alert = fetched.querySelector("[role=alert]");
  if (alert === null) {
    fail("failed");
    return;
  }
  alert.classList.add("refused");
  form.prepend(alert);
}

async function send(form: HTMLFormElement, button: HTMLElement | null): Promise<void> {
  latest += 1;
  const mine = latest;
  clearFailures();
  form.querySelector(".refused")?.remove();
  const fields = new URLSearchParams();
  for (const [name, value] of new FormData(form, button)) {
    if (typeof value === "string") {
      fields.append(name, value);
    }
  }
  const buttons = form.querySelectorAll("button");
  for (const each of buttons) {
    each.disabled = true;
  }
  try {
    // The server leads to the page to show next, which `fetch` follows.
    const answer = await fetch(form.action, { method: "POST", body: fields });
    const fetched = await documentOf(answer);
    if (mine !== latest) {
      return;
    }
    if (fetched === null) {
      fail("failed");
    } else if (answer.status === 422) {
      refuse(form, fetched);
    } else if (!show(fetched)) {
      fail("failed");
    } else if (answer.redirected) {
      const page = pathOf(answer.url);
      if (page === wanted()) {
        history.replaceState(null, "", addressOf(page));
      } else {
        history.pushState(null, "", addressOf(page));
      }
    }
  } catch {
    if (mine === latest) {
      fail("failed");
    }
  } finally {
    for (const each of buttons) {
      each.disabled = false;
    }
  }
}

/** A file of ours, which only a request with the merchant's session gets. */
async function download(link: HTMLAnchorElement): Promise<void> {
  clearFailures();
  try {
    const answer = await fetch(link.href);
    if (!answer.ok) {
      fail("failed");
      return;
    }
    const file = document.createElement("a");
    file.href = URL.createObjectURL(await answer.blob());
    file.download = link.download;
    file.click();
    URL.revokeObjectURL(file.href);
  } catch {
    fail("failed");
  }
}

document.addEventListener("click", (event) => {
  const link = event.target instanceof Element ? event.target.closest("a") : null;
  if (link === null || link.target !== "" || !link.href.startsWith(`${location.origin}${base}/`)) {
    return;
  }
  if (link.download !== "") {
    event.preventDefault();
    void download(link);
    return;
  }
  // A new tab, asked for on purpose, is the browser's.
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
    return;
  }
  event.preventDefault();
  const page = pathOf(link.href);
  history.pushState(null, "", addressOf(page));
  void load(page);
});

document.addEventListener("submit", (event) => {
  event.preventDefault();
  void send(event.target as HTMLFormElement, event.submitter);
});

// What is there to copy is selected whole.
document.addEventListener("focusin", (event) => {
  if (event.target instanceof HTMLInputElement && event.target.readOnly) {
    event.target.select();
  }
});

window.addEventListener("popstate", () => void load(wanted()));

async function open(): Promise<void> {
  try {
    const answer = await fetch(`${base}/open`, { method: "POST" });
    if (!answer.ok) {
      fail(((await answer.json()) as { error: string }).error);
      return;
    }
  } catch {
    fail("failed");
    return;
  }
  await load(wanted());
}

void open();
