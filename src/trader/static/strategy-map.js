'use strict';

(() => {
  const viewport = document.getElementById('strategy-map-viewport');
  const get = name => document.getElementById(`strategy-map-${name}`);
  const stage = get('stage'), world = get('world'), canvas = get('links'), list = get('nodes');
  const title = get('title'), note = get('note');
  const storageKey = 'orbit.strategy-map.v1';
  const nodeLimit = 80, depthLimit = 7;
  const columnGap = 58, rowGap = 16, margin = 110;
  const offsetLimit = 12000;
  const colors = ['#b2eb9f', '#a6b9e9', '#d5b288', '#b9a5d9', '#8dc6c1', '#d4a1b0'];
  const rootId = 'root';
  const rootColor = '#b2eb9f';
  const defaultNodes = [
    { id: rootId, parent: null, title: '내 매매 전략', note: '' },
    ...['관찰 지표', '진입 조건', '리스크 관리', '청산 기준'].map((label, index) => ({
      id: `starter-${index}`, parent: rootId, title: label, note: '', side: index % 2 ? -1 : 1,
    })),
  ];

  function readNodes() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey));
      if (!Array.isArray(saved) || !saved.length || saved.length > nodeLimit) return defaultNodes;
      const depths = new Map();
      for (const [index, item] of saved.entries()) {
        if (!item || typeof item.id !== 'string' || depths.has(item.id) || typeof item.title !== 'string'
            || typeof item.note !== 'string' || (index === 0 ? item.id !== rootId || item.parent !== null : !depths.has(item.parent))) return defaultNodes;
        const depth = index === 0 ? 0 : depths.get(item.parent) + 1;
        if (depth > depthLimit) return defaultNodes;
        depths.set(item.id, depth);
      }
      return saved;
    } catch {
      return defaultNodes;
    }
  }

  let nodes = readNodes(), selectedId = rootId, removedBranch = null;
  let zoom = 1, positions = new Map(), buttons = new Map(), drag = null, didCenter = false;
  let targetZoom = 1, zoomVelocity = 0, zoomFrame = 0, zoomTime = 0, zoomAnchor;
  let width = 0, height = 0;

  const nameOf = item => item.title.trim() || '이름 없는 가지';

  function save(message) {
    try {
      localStorage.setItem(storageKey, JSON.stringify(nodes));
      get('status').textContent = message;
    } catch {
      get('status').textContent = '브라우저 저장소를 사용할 수 없습니다.';
    }
  }

  function layout() {
    const children = new Map(nodes.map(node => [node.id, []]));
    for (const node of nodes.slice(1)) children.get(node.parent).push(node);
    const sizes = new Map();
    let tallestBranch = 44;
    for (const node of [...nodes].reverse()) {
      const branches = children.get(node.id).map(child => sizes.get(child.id));
      const count = 1 + branches.reduce((total, branch) => total + branch.count, 0);
      const rank = branches.length ? 1 + Math.max(...branches.map(branch => branch.rank)) : 0;
      const weight = Math.log2(count) * 1.8;
      const diameter = 108 + rank * 11 + weight;
      const size = node.id === rootId ? { width: diameter, height: diameter }
        : { width: 144 + rank * 15 + weight, height: 44 + rank * 7 + weight / 2 };
      if (node.id !== rootId) tallestBranch = Math.max(tallestBranch, size.height);
      sizes.set(node.id, { ...size, count, rank });
    }
    const rowStep = tallestBranch + rowGap;
    const groups = [-1, 1].map(side => ({ side, branches: children.get(rootId).filter(node => (node.side === -1 ? -1 : 1) === side) }));
    const coordinates = new Map();
    const rootSize = sizes.get(rootId);
    const halfColumns = [rootSize.width / 2];
    let biggestSide = 0;
    for (const { side, branches } of groups) {
      let cursor = 0;
      function place(node, depth, color) {
        const { width, height, rank } = sizes.get(node.id);
        halfColumns[depth] = Math.max(halfColumns[depth] || 0, width / 2);
        const descendants = children.get(node.id);
        const rows = descendants.map(child => place(child, depth + 1, color));
        const y = rows.length ? (rows[0] + rows.at(-1)) / 2 : cursor++ * rowStep;
        coordinates.set(node.id, { side, y, depth, color, width, height, rank });
        return y;
      }
      for (const [index, branch] of branches.entries()) {
        place(branch, 1, colors[(index * 2 + Number(side > 0)) % colors.length]);
      }
      const mid = Math.max(0, cursor - 1) * rowStep / 2;
      for (const point of coordinates.values()) if (point.side === side) point.y -= mid;
      biggestSide = Math.max(biggestSide, mid);
    }
    const columns = [0];
    for (let depth = 1; depth < halfColumns.length; depth++) {
      columns.push(columns.at(-1) + halfColumns[depth - 1] + columnGap + halfColumns[depth]);
    }
    const centerX = Math.max(220, columns.at(-1) + halfColumns.at(-1) + margin);
    const centerY = Math.max(rootSize.height / 2 + margin, biggestSide + tallestBranch / 2 + margin);
    coordinates.set(rootId, { side: 0, y: 0, depth: 0, color: rootColor, ...rootSize });
    let left = 0, top = 0, right = centerX * 2, bottom = centerY * 2;
    for (const node of nodes) {
      const point = coordinates.get(node.id);
      point.baseX = point.side * columns[point.depth] + centerX;
      point.baseY = point.y + centerY;
      point.x = point.baseX + offset(node.dx);
      point.y = point.baseY + offset(node.dy);
      left = Math.min(left, point.x - point.width / 2 - margin);
      top = Math.min(top, point.y - point.height / 2 - margin);
      right = Math.max(right, point.x + point.width / 2 + margin);
      bottom = Math.max(bottom, point.y + point.height / 2 + margin);
    }
    for (const point of coordinates.values()) shiftPoint(point, -left, -top);
    return { width: Math.ceil(right - left), height: Math.ceil(bottom - top), coordinates };
  }

  function bound(value, lower, upper) { return Math.max(lower, Math.min(upper, value)); }
  function offset(value) { return Number.isFinite(value) ? bound(value, -offsetLimit, offsetLimit) : 0; }
  function shiftPoint(point, dx, dy) {
    point.x += dx; point.baseX += dx;
    point.y += dy; point.baseY += dy;
  }

  function sizeStage() {
    world.style.transform = `scale(${zoom})`;
    stage.style.width = `${Math.ceil(width * zoom)}px`;
    stage.style.height = `${Math.ceil(height * zoom)}px`;
    stage.style.setProperty('--map-height', stage.style.height);
    stage.style.setProperty('--map-width', stage.style.width);
  }

  function visibleMapArea() {
    const toolbar = document.querySelector('.map-toolbar');
    const inspector = document.querySelector('.map-inspector');
    const view = viewport.getBoundingClientRect();
    const top = Math.max(0, toolbar.getBoundingClientRect().bottom - view.top + 12);
    const right = getComputedStyle(inspector).position === 'absolute'
      ? Math.min(viewport.clientWidth, inspector.getBoundingClientRect().left - view.left - 12)
      : viewport.clientWidth;
    return { top, right, width: right, height: viewport.clientHeight - top };
  }

  function reveal(id, center = false) {
    if (!viewport.clientWidth) return;
    const point = positions.get(id);
    const area = visibleMapArea();
    const x = stage.offsetLeft + world.offsetLeft + point.x * zoom;
    const y = stage.offsetTop + world.offsetTop + point.y * zoom;
    const padX = point.width * zoom / 2 + 12, padY = point.height * zoom / 2 + 12;
    if (center || x - padX < viewport.scrollLeft || x + padX > viewport.scrollLeft + area.right) {
      viewport.scrollLeft = x - area.width / 2;
    }
    if (center || y - padY < viewport.scrollTop + area.top || y + padY > viewport.scrollTop + viewport.clientHeight) {
      viewport.scrollTop = y - area.top - area.height / 2;
    }
  }

  function select(id) {
    selectedId = id;
    const item = nodes.find(node => node.id === id);
    for (const [nodeId, button] of buttons) button.setAttribute('aria-pressed', String(id === nodeId));
    title.value = item.title;
    note.value = item.note;
    get('add').disabled = nodes.length >= nodeLimit || positions.get(id).depth >= depthLimit;
    get('delete').disabled = id === rootId;
    get('undo').disabled = !removedBranch;
  }

  function drawLinks() {
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(canvas.width / width, 0, 0, canvas.height / height, 0, 0);
    ctx.clearRect(0, 0, width, height);
    for (const node of nodes.slice(1)) {
      const from = positions.get(node.parent), to = positions.get(node.id);
      const dx = to.x - from.x, dy = to.y - from.y;
      const horizontal = Math.abs(dx) * (from.height + to.height) >= Math.abs(dy) * (from.width + to.width);
      const radialScale = from.depth === 0 ? from.width / (2 * (Math.hypot(dx, dy) || 1)) : 0;
      const startX = from.x + (from.depth === 0 ? dx * radialScale : horizontal ? Math.sign(dx) * from.width / 2 : 0);
      const startY = from.y + (from.depth === 0 ? dy * radialScale : horizontal ? 0 : Math.sign(dy) * from.height / 2);
      ctx.beginPath();
      ctx.moveTo(startX, startY);
      if (horizontal) {
        const end = to.x - Math.sign(dx) * to.width / 2;
        const bend = (startX + end) / 2;
        ctx.bezierCurveTo(bend, startY, bend, to.y, end, to.y);
      } else {
        const end = to.y - Math.sign(dy) * to.height / 2;
        const bend = (startY + end) / 2;
        ctx.bezierCurveTo(startX, bend, to.x, bend, to.x, end);
      }
      ctx.strokeStyle = `${to.color}85`; ctx.lineWidth = to.depth === 1 ? 2.3 : 1.4;
      ctx.stroke();
    }
  }

  function placeButton(button, point) {
    button.style.left = `${point.x}px`;
    button.style.top = `${point.y}px`;
  }

  function resizeWorld() {
    world.style.width = `${width}px`; world.style.height = `${height}px`;
    sizeStage();
    const scale = Math.min(1, Math.sqrt(4_000_000 / (width * height)), 8192 / Math.max(width, height));
    canvas.width = Math.max(1, Math.floor(width * scale));
    canvas.height = Math.max(1, Math.floor(height * scale));
  }

  function render() {
    const geometry = layout();
    positions = geometry.coordinates; width = geometry.width; height = geometry.height;
    resizeWorld();
    drawLinks();
    buttons = new Map(nodes.map(node => {
      const point = positions.get(node.id);
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'map-node'; button.dataset.node = node.id;
      button.textContent = nameOf(node); button.title = nameOf(node);
      placeButton(button, point);
      button.style.width = `${point.width}px`; button.style.height = `${point.height}px`;
      button.style.setProperty('--branch-color', point.color);
      button.style.setProperty('--node-font-size', `${Math.min(17, 13 + point.rank * .65)}px`);
      button.classList.toggle('map-parent', point.rank > 0);
      button.classList.toggle('map-root', node.id === rootId);
      return [node.id, button];
    }));
    list.replaceChildren(...buttons.values());
    select(selectedId);
  }

  function fit() {
    if (!viewport.clientWidth) return;
    const area = visibleMapArea();
    const scale = Math.min(1, (area.width - 12) / width, (area.height - 12) / height);
    queueZoom(scale, area.width / 2, area.top + area.height / 2, positions.get(rootId));
  }

  function stopZoom() {
    if (zoomFrame) cancelAnimationFrame(zoomFrame);
    zoomFrame = 0; zoomTime = 0; zoomVelocity = 0; targetZoom = zoom;
  }

  function applyZoom(value) {
    zoom = value;
    sizeStage();
    viewport.scrollLeft = stage.offsetLeft + world.offsetLeft + zoomAnchor.worldX * zoom - zoomAnchor.x;
    viewport.scrollTop = stage.offsetTop + world.offsetTop + zoomAnchor.worldY * zoom - zoomAnchor.y;
  }

  function animateZoom(now) {
    const dt = zoomTime ? Math.min((now - zoomTime) / 1000, .025) : 1 / 60;
    zoomTime = now;
    zoomVelocity += ((targetZoom - zoom) * 200 - zoomVelocity * 19) * dt;
    if (Math.abs(targetZoom - zoom) < .001 && Math.abs(zoomVelocity) < .015) {
      applyZoom(targetZoom);
      zoomFrame = 0; zoomTime = 0; zoomVelocity = 0;
      return;
    }
    applyZoom(bound(zoom + zoomVelocity * dt, .18, 1.55));
    zoomFrame = requestAnimationFrame(animateZoom);
  }

  function queueZoom(value, x, y, point) {
    targetZoom = bound(value, .2, 1.5);
    zoomAnchor = {
      x, y,
      worldX: point?.x ?? (viewport.scrollLeft + x - stage.offsetLeft - world.offsetLeft) / zoom,
      worldY: point?.y ?? (viewport.scrollTop + y - stage.offsetTop - world.offsetTop) / zoom,
    };
    if (preferences.isReduced()) { applyZoom(targetZoom); stopZoom(); }
    else if (!zoomFrame) zoomFrame = requestAnimationFrame(animateZoom);
  }

  list.addEventListener('click', event => {
    const button = event.target.closest('.map-node');
    if (button) select(button.dataset.node);
  });
  for (const [input, field] of [[title, 'title'], [note, 'note']]) {
    input.addEventListener('input', () => {
      const item = nodes.find(node => node.id === selectedId);
      item[field] = input.value;
      const button = buttons.get(item.id);
      button.textContent = nameOf(item); button.title = nameOf(item);
      save('초안을 저장했습니다.');
    });
  }
  get('add').addEventListener('click', () => {
    if (get('add').disabled) return;
    const branches = nodes.filter(node => node.parent === rootId);
    const left = branches.filter(node => node.side === -1).length;
    const id = crypto.randomUUID();
    nodes = [...nodes, { id, parent: selectedId, title: '새 가지', note: '', side: left < branches.length - left ? -1 : 1 }];
    selectedId = id; render(); reveal(id);
    title.focus({ preventScroll: true }); title.select();
    save('가지를 추가했습니다.');
  });
  get('delete').addEventListener('click', () => {
    if (selectedId === rootId) return;
    const removed = new Set([selectedId]);
    for (const node of nodes) if (removed.has(node.parent)) removed.add(node.id);
    removedBranch = { id: selectedId, nodes: nodes.filter(node => removed.has(node.id)) };
    selectedId = removedBranch.nodes[0].parent;
    nodes = nodes.filter(node => !removed.has(node.id));
    render(); reveal(selectedId);
    get('undo').focus({ preventScroll: true });
    save('가지를 삭제했습니다. 삭제 취소로 복원할 수 있습니다.');
  });
  get('undo').addEventListener('click', () => {
    if (!removedBranch || nodes.length + removedBranch.nodes.length > nodeLimit) return;
    nodes = [...nodes, ...removedBranch.nodes];
    selectedId = removedBranch.id; removedBranch = null;
    render(); reveal(selectedId);
    buttons.get(selectedId).focus({ preventScroll: true });
    save('삭제한 가지를 복원했습니다.');
  });
  for (const [action, factor] of [['zoom-out', .8], ['zoom-in', 1.25]]) {
    get(action).addEventListener('click', () => {
      const area = visibleMapArea();
      queueZoom(targetZoom * factor, area.width / 2, area.top + area.height / 2);
    });
  }
  get('fit').addEventListener('click', fit);
  window.addEventListener('orbit-preference-change', ({ detail }) => {
    if (detail === 'reduceMotion' && preferences.isReduced() && zoomFrame) {
      applyZoom(targetZoom); stopZoom();
    }
  });
  viewport.addEventListener('wheel', event => {
    if (event.ctrlKey || drag || !event.deltaY) return;
    event.preventDefault();
    const rect = viewport.getBoundingClientRect();
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1;
    const amount = bound(event.deltaY * unit, -300, 300);
    queueZoom(targetZoom * Math.exp(-amount * .002), event.clientX - rect.left - viewport.clientLeft,
      event.clientY - rect.top - viewport.clientTop);
  }, { passive: false });
  viewport.addEventListener('scroll', () => {
    viewport.style.backgroundPosition = `${-viewport.scrollLeft % 22}px ${-viewport.scrollTop % 22}px`;
  }, { passive: true });
  viewport.addEventListener('pointerdown', event => {
    if (drag || event.button !== 0 || event.pointerType === 'touch') return;
    stopZoom();
    const button = event.target.closest('.map-node');
    const origin = { x: event.clientX + viewport.scrollLeft, y: event.clientY + viewport.scrollTop };
    if (button) {
      const id = button.dataset.node;
      const start = { ...positions.get(id) }, rect = world.getBoundingClientRect();
      drag = { id, button, origin, start, pointer: event.pointerId, moved: false,
        grabX: event.clientX - rect.left - start.x * zoom, grabY: event.clientY - rect.top - start.y * zoom };
      button.setPointerCapture(event.pointerId);
    } else {
      drag = { origin, pointer: event.pointerId };
      viewport.classList.add('map-dragging'); viewport.setPointerCapture(event.pointerId);
    }
  });
  viewport.addEventListener('pointermove', event => {
    if (drag?.pointer !== event.pointerId) return;
    if (!drag.id) {
      viewport.scrollLeft = drag.origin.x - event.clientX;
      viewport.scrollTop = drag.origin.y - event.clientY;
      return;
    }
    const dx = event.clientX + viewport.scrollLeft - drag.origin.x;
    const dy = event.clientY + viewport.scrollTop - drag.origin.y;
    if (!drag.moved && Math.hypot(dx, dy) < 4) return;
    if (!drag.moved) {
      drag.moved = true;
      select(drag.id);
      drag.button.classList.add('map-node-dragging');
    }
    const point = positions.get(drag.id), rect = world.getBoundingClientRect();
    point.x = point.baseX + offset((event.clientX - rect.left - drag.grabX) / zoom - point.baseX);
    point.y = point.baseY + offset((event.clientY - rect.top - drag.grabY) / zoom - point.baseY);
    expandMap(point, rect);
    placeButton(drag.button, point);
    drawLinks();
  });
  function expandMap(point, previousRect) {
    const left = Math.max(0, point.width / 2 - point.x);
    const top = Math.max(0, point.height / 2 - point.y);
    const right = Math.max(0, point.x + point.width / 2 - width);
    const bottom = Math.max(0, point.y + point.height / 2 - height);
    if (!(left || top || right || bottom)) return;
    const shiftX = left ? left + margin : 0, shiftY = top ? top + margin : 0;
    width = Math.ceil(width + shiftX + (right ? right + margin : 0));
    height = Math.ceil(height + shiftY + (bottom ? bottom + margin : 0));
    if (shiftX || shiftY) {
      shiftPoint(drag.start, shiftX, shiftY);
      for (const [id, position] of positions) {
        shiftPoint(position, shiftX, shiftY);
        placeButton(buttons.get(id), position);
      }
    }
    resizeWorld();
    const updatedRect = world.getBoundingClientRect();
    viewport.scrollLeft += updatedRect.left - previousRect.left + shiftX * zoom;
    viewport.scrollTop += updatedRect.top - previousRect.top + shiftY * zoom;
  }
  function finishDrag(event) {
    if (drag?.pointer !== event.pointerId) return;
    const { id, start, button, moved } = drag;
    drag = null;
    viewport.classList.remove('map-dragging');
    if (!moved) return;
    button.classList.remove('map-node-dragging');
    if (event.type !== 'pointerup') {
      positions.set(id, start);
      placeButton(button, start); drawLinks();
      return;
    }
    const node = nodes.find(node => node.id === id), point = positions.get(id);
    node.dx = point.x - point.baseX;
    node.dy = point.y - point.baseY;
    save('노드 위치를 저장했습니다.');
  }
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) viewport.addEventListener(event, finishDrag);

  render();
  new ResizeObserver(() => {
    if (!viewport.clientWidth || didCenter) return;
    didCenter = true;
    const area = visibleMapArea();
    zoom = Math.max(.47, Math.min(1, area.width / width, area.height / height));
    targetZoom = zoom;
    sizeStage(); reveal(rootId, true);
  }).observe(viewport);
})();
