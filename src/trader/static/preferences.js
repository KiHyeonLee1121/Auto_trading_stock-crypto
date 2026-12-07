'use strict';

const preferences = (() => {
  const key = 'orbit.preferences.v1';
  const defaults = {
    startView: 'home', reduceMotion: false, chartPeriod: '1d', chartStyle: 'candles',
    newsSymbol: '', newsAutoRefresh: true,
  };
  const choices = {
    startView: ['home', 'overview', 'markets', 'decisions', 'strategy'],
    chartPeriod: ['live', '1d', '1w', '1m', '3m'],
    chartStyle: ['candles', 'line'],
  };
  const deviceMotion = matchMedia('(prefers-reduced-motion: reduce)');
  let stored;
  try { stored = JSON.parse(localStorage.getItem(key)); } catch { stored = null; }
  const valid = (name, value) => {
    if (Object.hasOwn(choices, name)) return choices[name].includes(value);
    if (name === 'newsSymbol') return typeof value === 'string' && /^[A-Z0-9-]{0,20}$/.test(value);
    return typeof value === 'boolean';
  };
  const values = Object.fromEntries(Object.entries(defaults).map(([name, fallback]) => [
    name, valid(name, stored?.[name]) ? stored[name] : fallback,
  ]));
  const isReduced = () => values.reduceMotion || deviceMotion.matches;
  function syncMotion() { document.documentElement.toggleAttribute('data-reduced-motion', isReduced()); }
  function notify(name) {
    if (name === 'reduceMotion') syncMotion();
    window.dispatchEvent(new CustomEvent('orbit-preference-change', { detail: name }));
  }
  function update(name, value) {
    if (!Object.hasOwn(defaults, name) || !valid(name, value)) return false;
    values[name] = value;
    try {
      localStorage.setItem(key, JSON.stringify(values));
      return true;
    } catch {
      return false;
    } finally {
      notify(name);
    }
  }
  deviceMotion.addEventListener('change', () => notify('reduceMotion'));
  syncMotion();
  return { get: name => values[name], update, isReduced };
})();
