(async function () {
  "use strict";
  const base = new URL("../../../", location.href);
  const api = new URL("api/plugins/hermes-converse/", base);
  const status = document.querySelector("#status");
  const form = document.querySelector("form");
  const consent = document.querySelector("section");
  const input = document.querySelector("#voice-code");
  const label = document.querySelector("#voice-label");
  const code = document.querySelector("strong");
  const returned = new URLSearchParams(location.search).has("returned");
  history.replaceState(null, "", location.pathname);
  if (window.top !== window.self) {
    status.textContent = "Open this link directly in your browser.";
    return;
  }

  async function request(action, body) {
    const response = await fetch(new URL(action, api), {
      credentials: "same-origin", redirect: "error", cache: "no-store",
      ...(body && { method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(body) })
    });
    if (response.status === 401 && (body || !returned)) {
      // Re-enter the code after sign-in. Never replay a decision or put the code in a URL.
      const login = new URL("login", base);
      login.searchParams.set("next", location.pathname + "?returned=1");
      location.replace(login);
      return false;
    }
    if (response.status === 400 || response.status === 409) {
      enterCode("This code is invalid, expired or already used. Check your device.");
      return false;
    }
    if (response.status === 429) {
      status.textContent = "Too many attempts. Wait a minute and try again.";
      return false;
    }
    if (!response.ok) throw new Error();
    const result = await response.json();
    if (body && result.status !== (action === "check" ? "pending" : body.approved ? "approved" : "denied")) {
      throw new Error();
    }
    return true;
  }

  function enterCode(message = "") {
    consent.hidden = true;
    form.hidden = false;
    status.textContent = message;
    code.textContent = "";
    input.focus();
    input.select();
  }

  async function perform(task) {
    const controls = document.querySelectorAll("button, input");
    for (const control of controls) control.disabled = true;
    try {
      await task();
    } catch {
      status.textContent = "Hermes couldn’t complete this request. Reload the page and try again.";
    } finally {
      for (const control of controls) control.disabled = false;
    }
  }

  form.onsubmit = event => {
    event.preventDefault();
    const match = /^([a-z]{4})[- ]?([a-z]{4})$/i.exec(input.value.trim());
    if (!match) {
      status.textContent = "Enter the eight letters from your device.";
      return;
    }
    const user_code = (match[1] + "-" + match[2]).toUpperCase();
    perform(async () => {
      status.textContent = "Checking code…";
      if (!await request("check", { user_code })) return;
      code.textContent = user_code;
      status.textContent = "";
      form.hidden = true;
      consent.hidden = false;
    });
  };

  function decide(approved) {
    const name = label.value.trim();
    if (approved && !name) {
      status.textContent = "Enter a device label.";
      label.focus();
      return;
    }
    perform(async () => {
      const body = { user_code: code.textContent, approved, label: name || "Arya voice client" };
      if (!await request("decide", body)) return;
      consent.hidden = true;
      input.value = code.textContent = "";
      status.textContent = approved ? "Approved. Return to your voice client." : "Request denied.";
    });
  }

  document.querySelector("#change").onclick = () => enterCode();
  document.querySelector("#approve").onclick = () => decide(true);
  document.querySelector("#deny").onclick = () => decide(false);
  await perform(async () => {
    if (await request("credentials")) enterCode();
  });
})();
