// Home page: each space folds on a click of its name. The folded names are kept in localStorage; when a space
// folds or opens, the cards around it slide to their new places.
(function () {
  const KEY = 'dashboards.home-folded';
  const read = () => { try { const v = JSON.parse(localStorage.getItem(KEY)); return Array.isArray(v) ? v : []; } catch (e) { return []; } };
  const save = (names) => { try { localStorage.setItem(KEY, JSON.stringify(names)); } catch (e) { /* private window */ } };
  const groups = [...document.querySelectorAll('.home-group')];
  const still = matchMedia('(prefers-reduced-motion: reduce)');
  const EASE = 'cubic-bezier(0.2, 0.7, 0.2, 1)';

  const set = (group, folded) => {
    group.classList.toggle('folded', folded);
    group.querySelector('.home-space-toggle').setAttribute('aria-expanded', String(!folded));
  };

  // Everything that can move when the grid reflows. Groups are left out: moving one would move its cards twice.
  const movers = () => [...document.querySelectorAll('.home-space, .home-group > p, .home-card')]
    .filter((el) => el.getClientRects().length);

  // FLIP: note where each element is, apply the change, then play each one from its old place to its new one.
  function reflow(change) {
    const before = new Map(movers().map((el) => [el, el.getBoundingClientRect()]));
    change();
    for (const [el, was] of before) {
      if (!el.getClientRects().length) continue;
      const now = el.getBoundingClientRect();
      const dx = was.left - now.left, dy = was.top - now.top;
      if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;
      el.animate([{ transform: `translate(${dx}px, ${dy}px)` }, { transform: 'none' }], { duration: 320, easing: EASE });
    }
  }

  let busy = false;
  async function toggle(group) {
    if (busy) return;
    const folding = !group.classList.contains('folded');
    const name = group.dataset.space;
    save(folding ? [...new Set([...read(), name])] : read().filter((n) => n !== name));
    if (still.matches || !Element.prototype.animate) { set(group, folding); return; }
    busy = true;
    const cards = [...group.querySelectorAll('.home-group > p, .home-card')];
    if (folding) {
      await Promise.all(cards.map((c) => c.animate(
        [{ opacity: 1, transform: 'none' }, { opacity: 0, transform: 'scale(0.97)' }],
        { duration: 160, easing: 'ease-in', fill: 'forwards' },
      ).finished));
      reflow(() => set(group, true));
      cards.forEach((c) => c.getAnimations().forEach((a) => a.cancel()));
    } else {
      reflow(() => set(group, false));
      cards.forEach((c, i) => c.animate(
        [{ opacity: 0, transform: 'scale(0.97)' }, { opacity: 1, transform: 'none' }],
        { duration: 240, delay: 80 + i * 30, easing: 'ease-out', fill: 'backwards' },
      ));
    }
    busy = false;
  }

  const folded = read();
  groups.forEach((group) => {
    set(group, folded.includes(group.dataset.space));
    group.querySelector('.home-space-toggle').addEventListener('click', () => toggle(group));
  });
})();
