"use strict";
const element = id => document.getElementById(id);
element("authorization").addEventListener("submit", event => event.preventDefault());
element("code").value = new URLSearchParams(location.search).get("user_code") || "";
// Keep the profile key in page memory only; it never enters a URL or browser storage.
async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method, credentials: "omit", cache: "no-store", redirect: "error",
    headers: {"Authorization": `Bearer ${element("key").value}`, "X-Converse-Device": "1",
      "Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (!response.ok) {
    const messages = {400: "Check the code and label; the code may have expired.",
      401: "The profile API key was refused.", 403: "This request was refused.",
      409: "This code has already been approved or denied.", 429: "Too many attempts. Wait one minute."};
    throw new Error(messages[response.status] || "The server could not complete the request.");
  }
  return response.json();
}
async function action(button, run) {
  button.disabled = true;
  try { await run(); }
  catch (error) { element("status").textContent = error.message; }
  finally { button.disabled = false; }
}
for (const [id, approved] of [["approve", true], ["deny", false]]) {
  element(id).addEventListener("click", event => action(event.target, async () => {
    await api("/v1/audio/device", "POST", {user_code: element("code").value,
      label: element("label").value, approved});
    element("status").textContent = approved ? "Approved. Return to your voice client." : "Request denied.";
  }));
}
async function listCredentials() {
  const data = await api("/v1/audio/device/credentials");
  element("credentials").replaceChildren();
  for (const credential of data.credentials) {
    const item = document.createElement("li");
    item.append(document.createTextNode(`${credential.label} — created ${new Date(credential.created_at * 1000).toLocaleString()}, last used ${new Date(credential.last_used_at * 1000).toLocaleString()} `));
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Revoke";
    button.addEventListener("click", () => action(button, async () => {
      await api(`/v1/audio/device/credentials/${encodeURIComponent(credential.id)}`, "DELETE");
      item.remove();
      element("status").textContent = "Credential revoked. Its voice connections are closed.";
    }));
    item.append(button);
    element("credentials").append(item);
  }
  element("status").textContent = data.credentials.length ? "Credentials loaded." : "No authorized clients.";
}
element("list").addEventListener("click", event => action(event.target, listCredentials));
