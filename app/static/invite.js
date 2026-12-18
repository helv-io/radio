// helv.io Radio invite page (/auth/invite/<token>): pick a listener name and password, then sign in.
// The script tag sits in <head>, so wait for the page before looking for the form.
(() => {
  const start = () => {
    const $ = s => document.querySelector(s);
    const form = $("#invite-form");
    if (!form) return;
    const hint = $("#inv-hint"), go = $("#inv-go"), first = hint.textContent;
    const say = (msg, warn) => { hint.textContent = msg; hint.classList.toggle("warn", !!warn); };
    $("#inv-user").addEventListener("input", e => { e.target.value = e.target.value.toLowerCase().replace(/\s/g, ""); });
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape" || go.disabled) return;
      form.reset(); say(first); $("#inv-user").focus();
    });
    form.addEventListener("submit", async e => {
      e.preventDefault();
      const username = $("#inv-user").value.trim(), email = $("#inv-email").value.trim();
      const password = $("#inv-pass").value, again = $("#inv-pass2").value;
      if (!/^[a-z][a-z0-9._-]{2,31}$/.test(username)) return say("Use 3 to 32 lowercase letters, numbers, dots or dashes, starting with a letter.", true);
      if (!/^[^@\s]+@[^@\s]+\.[^@\s.]{2,}$/.test(email)) return say("That email doesn't look right.", true);
      if (password.length < 12) return say("Use a password of 12 characters or more.", true);
      if (password !== again) return say("The two passwords don't match.", true);
      go.disabled = true; say("Creating your account…");
      try {
        const r = await fetch(location.pathname, { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, email, password }) });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { go.disabled = false; return say(data.detail || "Couldn't create the account. Try again.", true); }
        form.hidden = true; $("#inv-name").textContent = data.username; $("#inv-done").hidden = false;
        $("#inv-done a").focus();
      } catch (err) { go.disabled = false; say("No connection. Try again.", true); }
    });
    $("#inv-user").focus();
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
