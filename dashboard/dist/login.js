(async function () {
  "use strict";
  // Resolve from dashboard-plugins/hermes-converse/dist/login.html, preserving the proxy mount.
  const base = new URL("../../../", location.href);
  const query = new URLSearchParams(location.search);
  const [handle, extra] = query.getAll("login");
  const status = document.querySelector("#status");
  const controls = document.querySelector("section");
  const expired = "This request is invalid or has expired. Start sign-in again from Arya.";
  const unavailable = "Hermes couldn’t complete sign-in. Try connecting again from Arya.";
  history.replaceState(null, "", location.pathname);
  if (window.top !== window.self || extra !== undefined || !/^[A-Za-z0-9_-]{43}$/.test(handle)) {
    status.textContent = expired;
    return;
  }

  async function post(action, approved) {
    const response = await fetch(new URL("api/plugins/hermes-converse/login/" + action, base), {
      method: "POST", credentials: "same-origin", redirect: "error", cache: "no-store",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ handle, approved })
    });
    if (response.status === 401 && (action === "decision" || !query.has("returned"))) {
      // After login ask again, never replay a decision when a session has expired.
      const login = new URL("login", base);
      login.searchParams.set("next", location.pathname + "?login=" + handle + "&returned=1");
      location.replace(login);
      return;
    }
    if (!response.ok) {
      status.textContent = response.status === 400 ? expired : unavailable;
      return;
    }
    return response.json();
  }

  try {
    const request = await post("request");
    if (!request) return;
    document.querySelector("h1").textContent = "Connect " + request.client + "?";
    status.textContent = request.client + " is requesting voice access to " + location.host + ".";
    document.querySelector("#callback").textContent = request.redirect_uri;
    controls.hidden = false;

    async function decide(approved) {
      for (const button of controls.querySelectorAll("button")) button.disabled = true;
      try {
        const result = await post("decision", approved);
        if (!result) return;
        if (!request.redirect_uri.startsWith("https://") || !result.location.startsWith(request.redirect_uri + "?")) {
          throw new Error("Unexpected callback");
        }
        status.textContent = "Returning to " + request.client + "…";
        location.replace(result.location);
      } catch {
        status.textContent = unavailable;
      } finally {
        controls.hidden = true;
      }
    }
    document.querySelector("#approve").onclick = () => decide(true);
    document.querySelector("#deny").onclick = () => decide(false);
  } catch {
    status.textContent = unavailable;
  }
})();
