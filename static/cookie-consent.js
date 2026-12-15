// LikePDF cookie consent banner (AdSense-ready).
// Stores the visitor choice locally; no advertising code is loaded by this script.
// When AdSense is approved, load Google's consent/ad scripts only after consent
// (or use Google's own CMP / Funding Choices message).
(function () {
  try {
    if (localStorage.getItem('likepdf_cookie_consent')) return;
  } catch (e) { return; }
  var bar = document.createElement('div');
  bar.setAttribute('role', 'dialog');
  bar.setAttribute('aria-label', 'Cookie consent');
  bar.style.cssText = 'position:fixed;left:16px;right:16px;bottom:16px;z-index:9999;max-width:640px;margin:0 auto;background:#0f172a;color:#e2e8f0;border-radius:16px;padding:16px 20px;font:14px/1.5 system-ui,sans-serif;box-shadow:0 12px 32px rgba(0,0,0,.25)';
  bar.innerHTML = '<strong style="color:#fff">Cookies on LikePDF</strong><br>' +
    'We use essential cookies to run the site and may use cookies for analytics and advertising (such as Google AdSense) to keep the tools free. ' +
    'See our <a href="/privacy-policy" style="color:#7dd3fc;text-decoration:underline">Privacy Policy</a>.' +
    '<div style="margin-top:12px;display:flex;gap:10px;flex-wrap:wrap">' +
    '<button id="lp-cookie-accept" style="background:#0284c7;color:#fff;border:0;border-radius:10px;padding:9px 18px;font-weight:700;cursor:pointer">Accept</button>' +
    '<button id="lp-cookie-decline" style="background:transparent;color:#e2e8f0;border:1px solid #475569;border-radius:10px;padding:9px 18px;font-weight:600;cursor:pointer">Decline</button></div>';
  document.body.appendChild(bar);
  function choose(value) {
    try { localStorage.setItem('likepdf_cookie_consent', value); } catch (e) {}
    bar.remove();
  }
  document.getElementById('lp-cookie-accept').onclick = function () { choose('accepted'); };
  document.getElementById('lp-cookie-decline').onclick = function () { choose('declined'); };
})();
