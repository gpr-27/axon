// Axon in Chrome: voice dictation helper (runs in the microphone page, because a side panel cannot ask for the mic).
(function () {
  'use strict';
  var btn = document.getElementById('allow');
  var msg = document.getElementById('msg');

  function notify(type) {
    try {
      var p = chrome.runtime.sendMessage({ type: type });
      if (p && p.catch) p.catch(function () {});
    } catch (e) { /* ignore */ }
  }

  btn.addEventListener('click', function () {
    btn.disabled = true;
    msg.textContent = '';
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      stream.getTracks().forEach(function (t) { t.stop(); });
      btn.hidden = true;
      msg.textContent = 'Microphone enabled. You can close this tab and use the mic button in the Axon panel.';
      notify('axon-mic-granted');
    }).catch(function () {
      btn.disabled = false;
      btn.textContent = 'Try again';
      msg.textContent = '';
      msg.appendChild(document.createTextNode('Microphone access was blocked. Enable it for Axon at '));
      var c = document.createElement('code');
      c.textContent = browserPage('settings/content/microphone');
      msg.appendChild(c);
      msg.appendChild(document.createTextNode(' (remove Axon from the blocked list), or click the site-settings icon in the address bar, then try again.'));
      notify('axon-mic-denied');
    });
  });
})();
