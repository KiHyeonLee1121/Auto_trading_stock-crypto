const marketChart = (() => {
  const canvas = $('quote-chart');
  const buttons = [...document.querySelectorAll('[data-chart-period]')];
  const dateFmt = new Intl.DateTimeFormat('ko-KR', {timeZone:'Asia/Seoul', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
  let symbol, period = preferences.get('chartPeriod'), line = preferences.get('chartStyle') === 'line';
  let points = [], fetching = false, requestId = 0;
  let lastLoad = 0, hover = null, selected, currentPoints = [];
  let viewport = null, plot = null, drawing = false, anchor = null, pointer = null;
  let drag = null, historyLoading = false, historyEnd = false, historyError = false;
  const MAX_POINTS = 2500;
  let chartFrame = 0;
  const drawings = new Map();
  const drawButton = $('quote-draw'), deleteButton = $('quote-delete'), resetButton = $('quote-zoom-reset');
  const zoomIn = $('quote-zoom-in'), zoomOut = $('quote-zoom-out');
  const drawingsKey = () => `${symbol}:${period}`;
  const activeLines = () => drawings.get(drawingsKey()) || [];
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  function syncTools() {
    drawButton.disabled = !currentPoints.length;
    drawButton.setAttribute('aria-pressed', String(drawing));
    canvas.classList.toggle('drawing', drawing);
    deleteButton.disabled = !anchor && !activeLines().length;
    resetButton.disabled = !viewport;
    zoomIn.disabled = !plot || plot.count <= Math.min(8,currentPoints.length);
    zoomOut.disabled = !plot || plot.count >= currentPoints.length;
    canvas.classList.toggle('panning', Boolean(drag?.moved));
    const motionHint = matchMedia('(max-width: 840px)').matches
      ? '좌우로 밀기 · +/−로 확대·축소'
      : '좌우 드래그로 이동 · 휠로 확대·축소';
    const hint = drawing ? (anchor ? '두 번째 점을 선택하세요' : '첫 번째 점을 선택하세요')
      : historyLoading ? '이전 시세 불러오는 중…'
      : historyError ? '이전 시세를 불러오지 못했습니다. 다시 드래그하세요.'
      : historyEnd && plot?.start === 0 ? '불러올 수 있는 가장 오래된 시점'
      : `${viewport ? `표시 ${viewport.count}봉 · ` : ''}${motionHint}`;
    if ($('quote-chart-tip').textContent !== hint) set('quote-chart-tip',hint);
  }
  function stopDrawing() {
    drawing = false;
    anchor = null;
    pointer = null;
  }
  function zoomChart(stepDirection, offsetX) {
    if (!plot || currentPoints.length < 2) return false;
    const total = currentPoints.length;
    const {start,count,left,right} = plot;
    const minimum = Math.min(8,total);
    const next = clamp(Math.round(count * (stepDirection < 0 ? .8 : 1.25)), minimum,total);
    if (next === count) return false;
    const fraction = clamp((offsetX-left)/(right-left),0,1);
    const index = start + (count-1)*fraction;
    viewport = next === total ? null : {count:next, start:clamp(Math.round(index-(next-1)*fraction),0,total-next)};
    draw();
    return true;
  }

  function pointAt(event) {
    if (!plot) return null;
    const {left,right,top,bottom,start,count,min,max} = plot;
    if (event.offsetX<left || event.offsetX>right || event.offsetY<top || event.offsetY>bottom) return null;
    const i = start+clamp(Math.floor((event.offsetX-left)/(right-left)*count),0,count-1);
    return {t:currentPoints[i].t, p:max-((event.offsetY-top)/(bottom-top))*(max-min)};
  }

  function fitTail(latest) {
    const first = viewport ? currentPoints[viewport.start]?.t : null;
    const merged = new Map(points.map(p => [p.t,p]));
    for (const p of latest) merged.set(p.t,p);
    points = [...merged.values()].sort((a,b)=>a.t-b.t).slice(-MAX_POINTS);
    if (first != null) {
      const start = points.findIndex(p=>p.t>=first);
      viewport = {...viewport, start:Math.max(0,start)};
    }
  }

  async function loadEarlier(wanted) {
    if (historyLoading || historyEnd || !points.length || !plot || fetching) return;
    if (points.length >= MAX_POINTS) {historyEnd=true; syncTools(); return;}
    const before = points[0].t;
    const id = requestId;
    historyLoading = true;
    historyError = false;
    syncTools();
    try {
      const response = await api(`/api/market-chart/${encodeURIComponent(symbol)}?period=${period}&before=${before}`);
      if (id !== requestId) return;
      const older = response.points.filter(p=>p.t<before).slice(-(MAX_POINTS-points.length));
      if (!older.length) historyEnd = true;
      else {
        const count=plot.count;
        const first=currentPoints[plot.start]?.t;
        points=[...older,...points];
        const previousIndex=points.findIndex(p=>p.t===first);
        const distance=Math.min(older.length,Math.max(1,wanted),Math.ceil(count*.75));
        viewport={count,start:Math.max(0,previousIndex-(plot.start === 0 ? distance : 0))};
      }
    } catch {
      if (id === requestId) historyError = true;
    } finally {
      if (id === requestId) {historyLoading=false; draw();}
    }
  }

  async function load() {
    if (!symbol || fetching || historyLoading || drag) return;
    const id = ++requestId;
    fetching = true;
    if (!points.length) set('quote-chart-status','차트를 불러오는 중…');
    try {
      const response = await api(`/api/market-chart/${encodeURIComponent(symbol)}?period=${period}`);
      if (id !== requestId) return;
      fitTail(response.points);
      set('quote-chart-status','');
    } catch (error) {
      if (id !== requestId) return;
      set('quote-chart-status', points.length ? '갱신 실패 · 이전 차트 표시 중' : error.message);
    } finally {
      if (id === requestId) {
        fetching = false;
        lastLoad = Date.now();
        draw();
      }
    }
  }

  function reset() {
    ++requestId;
    fetching = false;
    lastLoad = 0;
    points = [];
    hover = null;
    viewport = null;
    currentPoints = [];
    drag = null;
    historyLoading = historyEnd = historyError = false;
    plot = null;
    stopDrawing();
  }

  function update() {
    const quotes = state?.watchlist_quotes;
    $('market-chart-card').hidden = !quotes?.length;
    if (!quotes?.length) return;
    const visible = quotes.filter(q => marketFilter === 'ALL' || q.market === marketFilter);
    selected = visible.find(q => q.symbol === symbol) || visible[0];
    if (!selected) return;
    if (symbol !== selected.symbol) {
      symbol = selected.symbol;
      reset();
    }
    set('quote-chart-title', `${selected.name} · ${symbol}`);
    set('quote-chart-price', price(selected.price, selected.currency));
    set('quote-chart-change', pct(selected.change_pct));
    $('quote-chart-change').className = changeClass(selected.change_pct);
    const source = selected.market === 'CRYPTO' ? '업비트 · 최근 체결' : 'Yahoo Finance · 정규장 시세 · 지연 가능';
    set('quote-chart-source', selected.ts ? `${source} · ${dateFmt.format(new Date(selected.ts))} KST` : source);
    const style = $('quote-chart-style');
    style.hidden = period === 'live';
    style.textContent = line ? '캔들로 보기' : '라인으로 보기';
    buttons.forEach(b => {
      b.classList.toggle('selected', b.dataset.chartPeriod === period);
      b.setAttribute('aria-pressed', String(b.dataset.chartPeriod === period));
    });
    document.querySelectorAll('[data-quote-symbol]').forEach(b => {
      b.setAttribute('aria-pressed', String(b.dataset.quoteSymbol === symbol));
    });
    if (!lastLoad || (period === 'live' && Date.now() - lastLoad > 30000)) void load();
    draw();
  }

  function draw() {
    if (!chartFrame) chartFrame=requestAnimationFrame(paint);
  }

  function paint() {
    chartFrame=0;
    const {width:w, height:h} = canvas.getBoundingClientRect();
    if (!w || !h || !selected) return;
    const dpr = Math.min(devicePixelRatio || 1,2);
    const width=Math.round(w*dpr), height=Math.round(h*dpr);
    if (canvas.width!==width) canvas.width=width;
    if (canvas.height!==height) canvas.height=height;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr,0,0,dpr,0,0);
    ctx.clearRect(0,0,w,h);
    let data = [...points];
    if (period === 'live' && selected.price != null && selected.ts) {
      const t = Math.floor(Date.parse(selected.ts) / 60000)*60;
      const p = Number(selected.price);
      const last = data.at(-1);
      if (!last || (t > last.t && selected.market === 'CRYPTO')) data.push({t,o:p,h:p,l:p,c:p,v:null});
      else if (t === last.t) data[data.length-1] = {...last, c:p,h:Math.max(last.h,p),l:Math.min(last.l,p)};
    }
    currentPoints = data;
    plot = null;
    if (!data.length) { set('quote-chart-readout',''); syncTools(); return; }
    const count = Math.min(viewport?.count ?? data.length,data.length);
    const start = clamp(viewport?.start ?? 0,0,data.length-count);
    data = data.slice(start,start+count);
    const left = 15, right = w - (w < 500 ? 69 : 89), top = 14, bottom = h - 79, volumeBottom = h - 31;
    const step = (right-left)/Math.max(data.length, 1);
    const x = i => left+step*(i+.5);
    const low = Math.min(...data.map(p=>p.l)), high = Math.max(...data.map(p=>p.h));
    const padding = Math.max((high-low)*.11, high*.0006);
    const min = low-padding, max = high+padding;
    const y = p => top+(max-p)/(max-min)*(bottom-top);
    plot = {left,right,top,bottom,min,max,start,count};
    ctx.font = '11px system-ui';
    ctx.textBaseline = 'middle';
    for (let j=0;j<=5;j++) {
      const v=max-j*(max-min)/5, row=y(v);
      ctx.strokeStyle='#2a2c2f'; ctx.beginPath();ctx.moveTo(left,row);ctx.lineTo(right,row);ctx.stroke();
      ctx.fillStyle='#a4a8ae';ctx.fillText(price(v,selected.currency),right+7,row);
    }
    const ticks = Math.min(w < 500 ? 3 : 5,data.length);
    for (let j=0;j<ticks;j++) {
      const i = Math.round((data.length-1)*j/Math.max(1,ticks-1));
      const label=dateFmt.format(new Date(data[i].t*1000));
      ctx.fillStyle='#a4a8ae';ctx.fillText(label,Math.max(left,Math.min(right-ctx.measureText(label).width,x(i)-33)),h-12);
    }
    const maxVolume=Math.max(1,...data.map(p=>Number(p.v)||0));
    data.forEach((p,i)=>{
      const up=p.c>=p.o;
      const color=up ? '#aee69a' : '#f48192';
      const bar=Math.max(1,Math.min(12,step*.62)), px=x(i);
      if (p.v) {
        const height=Number(p.v)/maxVolume*35;
        ctx.fillStyle=up?'#3d5538':'#613440';
        ctx.fillRect(px-bar/2,volumeBottom-height,bar,height);
      }
      if (line || period==='live') return;
      ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(px,y(p.h));ctx.lineTo(px,y(p.l));ctx.stroke();
      ctx.fillStyle=color;ctx.fillRect(px-bar/2,Math.min(y(p.o),y(p.c)),bar,Math.max(1,Math.abs(y(p.o)-y(p.c))));
    });
    if (line || period==='live') {
      const trace = () => data.forEach((p,i)=>i ? ctx.lineTo(x(i),y(p.c)) : ctx.moveTo(x(i),y(p.c)));
      const fill=ctx.createLinearGradient(0,top,0,bottom);
      fill.addColorStop(0,'#aee69a29');fill.addColorStop(1,'#aee69a00');
      ctx.beginPath();trace();ctx.lineTo(x(data.length-1),bottom);ctx.lineTo(x(0),bottom);ctx.closePath();
      ctx.fillStyle=fill;ctx.fill();
      ctx.beginPath();trace();ctx.lineWidth=2;ctx.strokeStyle='#b1ed9b';ctx.stroke();ctx.lineWidth=1;
      const i=data.length-1;ctx.beginPath();ctx.arc(x(i),y(data[i].c),3.5,0,Math.PI*2);ctx.fillStyle='#b1ed9b';ctx.fill();
    }
    const xAtTime = stamp => {
      const idx=currentPoints.findIndex(p=>p.t>=stamp);
      if (idx < 0) return x(currentPoints.length-start);
      if (idx === 0 || currentPoints[idx].t === stamp) return x(idx-start);
      const fraction=(stamp-currentPoints[idx-1].t)/(currentPoints[idx].t-currentPoints[idx-1].t);
      return x(idx-1+fraction-start);
    };
    const drawTrend = ([a,b], draft=false) => {
      if (!a || !b) return;
      ctx.strokeStyle = draft ? '#a6abbe' : '#bdaaff';
      ctx.lineWidth=2;
      ctx.setLineDash(draft ? [5,4] : []);
      ctx.beginPath(); ctx.moveTo(xAtTime(a.t),y(a.p)); ctx.lineTo(xAtTime(b.t),y(b.p)); ctx.stroke();
      ctx.setLineDash([]);
      ctx.lineWidth=1;
      ctx.fillStyle=ctx.strokeStyle;
      for (const point of [a,b]) {
        ctx.beginPath();ctx.arc(xAtTime(point.t),y(point.p),3,0,Math.PI*2);ctx.fill();
      }
    };
    ctx.save();
    ctx.beginPath(); ctx.rect(left,top,right-left,bottom-top); ctx.clip();
    activeLines().forEach(trend=>drawTrend(trend));
    if (anchor && pointer) drawTrend([anchor,pointer],true);
    ctx.restore();
    syncTools();
    const i = hover == null ? data.length - 1 : Math.max(0,Math.min(data.length-1,Math.floor((hover-left)/step)));
    const p = data[i];
    if (hover != null) {
      ctx.setLineDash([4,4]);ctx.strokeStyle='#848a95';ctx.beginPath();
      ctx.moveTo(x(i),top);ctx.lineTo(x(i),volumeBottom);ctx.moveTo(left,y(p.c));ctx.lineTo(right,y(p.c));ctx.stroke();
      ctx.setLineDash([]);
    }
    set('quote-chart-readout',`${dateFmt.format(new Date(p.t*1000))} KST  ·  시 ${price(p.o,selected.currency)}  고 ${price(p.h,selected.currency)}  저 ${price(p.l,selected.currency)}  종 ${price(p.c,selected.currency)}  ·  거래량 ${number(p.v)}`);
  }

  $('markets-table').addEventListener('click', event => {
    const picker=event.target.closest('[data-quote-symbol]');
    if (!picker) return;
    symbol=picker.dataset.quoteSymbol;
    reset();
    update();
    $('market-chart-card').scrollIntoView({block:'nearest',behavior:preferences.isReduced() ? 'instant' : 'smooth'});
  });
  window.addEventListener('orbit-preference-change', ({ detail }) => {
    if (detail === 'chartPeriod') { period = preferences.get('chartPeriod'); reset(); }
    else if (detail === 'chartStyle') line = preferences.get('chartStyle') === 'line';
  });
  buttons.forEach(b=>b.addEventListener('click',()=>{
    if (b.dataset.chartPeriod === period) return;
    period=b.dataset.chartPeriod;
    reset();
    update();
  }));
  $('quote-chart-style').addEventListener('click',()=>{line=!line;update();});
  canvas.addEventListener('pointerdown',e=>{
    if (drawing || !plot || !e.isPrimary || e.button !== 0) return;
    if (e.offsetX < plot.left || e.offsetX > plot.right) return;
    drag={id:e.pointerId, at:e.clientX, start:plot.start, count:plot.count,
          step:(plot.right-plot.left)/plot.count, moved:false, overshoot:0};
    canvas.setPointerCapture(e.pointerId);
  });
  canvas.addEventListener('pointermove', e=>{
    if (!currentPoints.length) return;
    if (drag?.id === e.pointerId) {
      const pixels=e.clientX-drag.at;
      if (!drag.moved && Math.abs(pixels)<4) return;
      drag.moved=true;
      const target=drag.start-Math.round(pixels/drag.step);
      drag.overshoot=Math.max(0,-target);
      viewport={count:drag.count,start:clamp(target,0,currentPoints.length-drag.count)};
      hover=null;
      draw();
      return;
    }
    if (e.pointerType !== 'touch') { hover=e.offsetX;pointer=pointAt(e);draw(); }
  });
  function endDrag(e) {
    if (drag?.id !== e.pointerId) return;
    const older = e.type === 'pointerup' && drag.moved ? drag.overshoot : 0;
    drag=null;
    draw();
    if (older) void loadEarlier(older);
  }
  for (const event of ['pointerup','pointercancel','lostpointercapture']) canvas.addEventListener(event,endDrag);
  canvas.addEventListener('pointerleave',()=>{hover=null;pointer=null;draw();});
  canvas.addEventListener('wheel', e=>{
    if (!plot || drag || e.ctrlKey || e.metaKey || e.deltaY === 0) return;
    if (e.offsetX < plot.left || e.offsetX > plot.right) return;
    e.preventDefault();
    zoomChart(e.deltaY,e.offsetX);
  }, {passive:false});
  canvas.addEventListener('keydown',e=>{
    if (e.key === 'Escape' && drawing) {stopDrawing();draw();return;}
    if (!plot || !['+','=','-','0','ArrowLeft','ArrowRight'].includes(e.key)) return;
    e.preventDefault();
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      const shift=Math.max(1,Math.floor(plot.count/5))*(e.key === 'ArrowLeft' ? -1 : 1);
      const start=plot.start+shift;
      viewport={count:plot.count,start:clamp(start,0,currentPoints.length-plot.count)};
      draw();
      if (start<0) void loadEarlier(-start);
    } else if (e.key==='0') { viewport=null;draw(); }
    else zoomChart(e.key==='-'?1:-1,(plot.left+plot.right)/2);
  });
  canvas.addEventListener('click',e=>{
    if (!drawing) return;
    const point = pointAt(e);
    if (!point) return;
    if (!anchor) anchor = point;
    else {
      const trends = activeLines();
      drawings.set(drawingsKey(), [...trends.slice(-29),[anchor,point]]);
      stopDrawing();
    }
    draw();
  });
  drawButton.addEventListener('click',()=>{
    if (drawing) stopDrawing();
    else { drawing=true; canvas.focus({preventScroll:true}); }
    draw();
  });
  deleteButton.addEventListener('click',()=>{
    if (anchor) stopDrawing();
    else drawings.set(drawingsKey(),activeLines().slice(0,-1));
    draw();
  });
  for (const [button,direction] of [[zoomIn,-1],[zoomOut,1]]) {
    button.addEventListener('click',()=>{ if (plot) zoomChart(direction,(plot.left+plot.right)/2); });
  }
  resetButton.addEventListener('click',()=>{ viewport=null;draw(); });
  new ResizeObserver(()=>draw()).observe(canvas);
  if (currentView === 'markets') queueMicrotask(update);
  return {update};
})();
