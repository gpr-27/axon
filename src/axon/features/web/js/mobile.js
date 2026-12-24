
// ---- phone shell: keep the screen exactly the visible area while the keyboard is open ----
(() => {
  const root = document.documentElement, vv = window.visualViewport;
  const loop = /^(localhost|127\.\d+\.\d+\.\d+|\[?::1\]?)$/.test(location.hostname);
  if (!loop) root.classList.add('is-phone');   // the Terminal and Browser tools run on the computer, not on a paired phone
  let raf = 0;
  const fit = () => {
    raf = 0;
    const h = vv ? vv.height : innerHeight;
    const kb = vv ? Math.max(0, innerHeight - vv.height - vv.offsetTop) : 0;
    const open = kb > 120 && matchMedia('(max-width:900px),(pointer:coarse)').matches;
    root.style.setProperty('--vvh', Math.round(h) + 'px');
    root.classList.toggle('kb-open', open);
    if (open && (window.scrollY || (vv && vv.offsetTop))) window.scrollTo(0, 0);   // the page itself never scrolls; the sheet follows the visible area
  };
  const sched = () => { if (!raf) raf = requestAnimationFrame(fit); };
  if (vv) { vv.addEventListener('resize', sched); vv.addEventListener('scroll', sched); }
  addEventListener('orientationchange', () => setTimeout(sched, 250));
  addEventListener('resize', sched);
  document.addEventListener('focusin', (e) => { if (e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) setTimeout(() => { sched(); try { e.target.scrollIntoView({ block: 'nearest' }); } catch (_) {} }, 300); });
  sched();
  // the progress slide-over gets one visible close button (it was only closable by tapping the dimmed strip)
  const addClose = () => {
    const rp = document.getElementById('rpanel');
    if (!rp || rp.querySelector('.mclose')) return !!rp;
    const b = document.createElement('button'); b.type = 'button'; b.className = 'mclose'; b.setAttribute('aria-label', 'Close panel'); b.textContent = '\u2715';
    b.addEventListener('click', () => { if (typeof togglePanel === 'function') togglePanel('right'); else document.body.classList.remove('drawer-right'); });
    rp.append(b); return true;
  };
  if (!addClose()) { const mo = new MutationObserver(() => { if (addClose()) mo.disconnect(); }); mo.observe(document.body, { childList: true, subtree: true }); }
})();
