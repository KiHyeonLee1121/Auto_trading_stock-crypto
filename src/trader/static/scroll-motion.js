'use strict';

(() => {
  if (!window.IntersectionObserver || !Element.prototype.animate) return;

  const sectionSelector = 'article:not(.list-section, .news-row), .list-section > .card-head, .status-strip';
  const rowSelector = [
    '.table-scroll tbody > tr:not(:has(.empty-state))', '.activity-list > .activity-item',
    '.strategy-list > .strategy-card', '.health-list > .health-row', '.capabilities > .capability', '.news-list > .news-row',
  ].join(', ');
  const main = document.querySelector('main');
  const header = document.querySelector('.site-header');
  const dialog = document.getElementById('paper-activity');
  const observed = new Map();
  const animations = new WeakMap();
  const scrollPositions = new WeakMap();
  let direction = 1;
  let lastScroll = -Infinity;
  let observer;
  let observingDialog;

  function animateEntry(target, offset, delay) {
    if (target.matches(':focus-within')) return;
    animations.get(target)?.cancel();
    animations.set(target, target.animate([
      { transform: offset, opacity: .25 },
      { transform: 'none', opacity: 1 },
    ], { duration: 440, delay, easing: 'cubic-bezier(.16, 1, .3, 1)', fill: 'backwards' }));
  }

  function handleIntersections(entries) {
    const enteredRows = [];
    const scrolled = !preferences.isReduced() && performance.now() - lastScroll < 180;
    for (const { target, intersectionRatio, boundingClientRect } of entries) {
      const state = observed.get(target);
      if (!state) continue;
      const visible = intersectionRatio > 0;
      if (visible && state.visible === false && scrolled && animations.get(target)?.playState !== 'running') {
        if (state.row) enteredRows.push({ target, top: boundingClientRect.top });
        else animateEntry(target, `translateY(${direction * 36}px)`, 0);
      }
      state.visible = visible;
    }

    enteredRows.sort((first, second) => direction * (first.top - second.top));
    enteredRows.forEach(({ target }, index) => {
      animateEntry(target, `translateX(${-direction * 48}px)`, Math.min(index, 7) * 45);
    });
  }

  function syncTargets() {
    if (observingDialog !== dialog.open) { startObserver(); return; }
    const scope = dialog.open ? dialog : main.querySelector('.view.active');
    const targets = new Set(scope?.querySelectorAll(`${sectionSelector}, ${rowSelector}`));
    for (const target of observed.keys()) {
      if (targets.has(target)) continue;
      observer.unobserve(target);
      animations.get(target)?.cancel();
      observed.delete(target);
    }
    for (const target of targets) {
      if (observed.has(target)) continue;
      observed.set(target, { row: target.matches(rowSelector), visible: null });
      observer.observe(target);
    }
  }

  function startObserver() {
    observer?.disconnect();
    for (const target of observed.keys()) animations.get(target)?.cancel();
    observed.clear();
    observingDialog = dialog.open;
    observer = new IntersectionObserver(handleIntersections, {
      rootMargin: `${observingDialog ? 0 : -header.offsetHeight}px 0px 0px`,
      threshold: [0, .08],
    });
    syncTargets();
  }

  document.addEventListener('scroll', event => {
    const scroller = event.target === document ? document.scrollingElement : event.target;
    const top = scroller.scrollTop;
    const previous = scrollPositions.get(scroller) ?? 0;
    if (top === previous) return;
    scrollPositions.set(scroller, top);
    direction = top > previous ? 1 : -1;
    lastScroll = performance.now();
  }, { capture: true, passive: true });
  document.addEventListener('focusin', event => {
    if (!event.target.matches(':focus-visible')) return;
    const target = event.target.closest(`${sectionSelector}, ${rowSelector}`);
    if (target) animations.get(target)?.cancel();
  });

  const mutations = new MutationObserver(syncTargets);
  mutations.observe(main, { childList: true, subtree: true });
  for (const view of main.querySelectorAll('.view')) mutations.observe(view, { attributes: true, attributeFilter: ['class'] });
  mutations.observe(dialog, { childList: true, subtree: true, attributes: true, attributeFilter: ['open', 'hidden'] });
  window.addEventListener('orbit-preference-change', ({ detail }) => {
    if (detail === 'reduceMotion' && preferences.isReduced()) {
      for (const target of observed.keys()) animations.get(target)?.cancel();
    }
  });
  window.addEventListener('resize', startObserver);
  startObserver();
})();
