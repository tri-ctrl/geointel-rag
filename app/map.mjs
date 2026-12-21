// MapLibre uses only the signed-in API response. No tiles, geocoder or remote styles.
const $ = id => document.getElementById(id);
const empty = {type:'FeatureCollection', features:[]};

export function stationMap(run, signal) {
  let map, original, period, requestNumber = 0;
  const dateInputs = [$('mapFrom'), $('mapTo')];

  function notice(title, hint) {
    $('mapTitle').textContent = title;
    $('mapHint').textContent = hint;
    $('mapNotice').hidden = !title;
  }

  function clear() {
    requestNumber++;
    map?.remove();
    map = null;
    original = period = null;
    for (const id of ['stationMap','mapFilters','clearMap','resetMap','stationList']) $(id).hidden = true;
    for (const id of ['stationList','mapBounds','mapStatus','mapCredit']) $(id).replaceChildren();
    for (const input of dateInputs) input.value = '';
    $('loadMap').textContent = 'Open station map';
    $('stationState').textContent = 'No layer loaded';
    notice('Map workspace','Open the map to check station availability in your workspace.');
  }

  function bounds() {
    const b = map.getBounds();
    return [b.getWest(),b.getSouth(),b.getEast(),b.getNorth()];
  }

  function showBounds() {
    const [w,s,e,n] = bounds().map(v => v.toFixed(4));
    $('mapBounds').textContent = 'View · ' + w + '° to ' + e + '° longitude · ' + s + '° to ' + n + '° latitude';
  }

  function invalidate() {
    if (!map?.getSource('stations')) return;
    requestNumber++;
    map.getSource('stations').setData(empty);
    $('stationList').replaceChildren();
    $('stationList').hidden = true;
    $('stationState').textContent = 'Filter changed';
    $('mapStatus').textContent = '';
    notice('Area changed','Select Search this area to refresh station records.');
    showBounds();
  }

  function reset() {
    dateInputs.forEach((input,i) => { input.value = period[i]; });
    map.fitBounds(original, {padding:25, animate:false});
    invalidate();
  }

  async function open(data, current) {
    const lib = await import('/vendor/maplibre/maplibre-gl.mjs');
    if (current.aborted) return;
    lib.setWorkerUrl(new URL('/vendor/maplibre/maplibre-gl-worker.mjs',location.origin).href);
    lib.setWorkerCount(1);
    original = data.viewport;
    period = data.source.metadata.time_extent;
    $('stationMap').hidden = false;
    map = new lib.Map({
      container:'stationMap', bounds:original, fitBoundsOptions:{padding:25, animate:false},
      attributionControl:false, renderWorldCopies:false, dragRotate:false, pitchWithRotate:false,
      minZoom:2, maxZoom:17, maxPitch:0, fadeDuration:0,
      style:{version:8,sources:{stations:{type:'geojson',data:empty}},
        layers:[{id:'locations',type:'circle',source:'stations',paint:{
          'circle-radius':6,'circle-color':'#80e5dc','circle-stroke-width':2,'circle-stroke-color':'#071726'
        }}]}
    });
    const instance = map;
    map.getCanvas().setAttribute('aria-label','Station map. Use arrow keys to pan and plus or minus to zoom.');
    map.addControl(new lib.NavigationControl({showCompass:false}),'top-right');
    await new Promise((resolve,reject) => {
      const timer = setTimeout(() => reject(Error('Map load timeout')),15000);
      const finish = () => {clearTimeout(timer); resolve();};
      instance.once('load',finish);
      instance.once('remove',finish);
      instance.on('error', () => {
        clearTimeout(timer);
        if (instance !== map) return;
        reject(Error('Rendering failed'));
        clear();
        $('mapStatus').textContent = 'Station map unavailable. Check WebGL and retry.';
      });
    });
    if (current.aborted || instance !== map) return;
    for (const id of ['mapFilters','clearMap','resetMap']) $(id).hidden = false;
    dateInputs.forEach((input,i) => {
      [input.min,input.max] = period;
      input.value = period[i];
      input.onchange = invalidate;
    });
    $('loadMap').textContent = 'Search this area';
    map.on('moveend',invalidate);
    showBounds();
  }

  function display(data) {
    const {features} = data.collection;
    map.getSource('stations').setData(data.collection);
    const list = $('stationList');
    list.replaceChildren();
    list.hidden = !features.length;
    for (const {properties} of features) {
      const item = document.createElement('p');
      item.textContent = properties.name + ' · ' + properties.observed_on;
      list.append(item);
    }
    $('stationState').textContent = features.length ? features.length + ' matching stations' : 'INSUFFICIENT_DATA';
    if (features.length) notice('', '');
    else notice('No station points','Pan or zoom to select an area. No external basemap is loaded.');
    const credit = $('mapCredit');
    const link = document.createElement('a');
    link.href = data.source.url;
    link.rel = 'noopener noreferrer';
    link.target = '_blank';
    link.textContent = 'FGIC · Union Atlas, layer 50';
    credit.replaceChildren(link,' · '+period.join(' – ')+' · '+(data.import ? 'Latest matching date per station' : 'Metadata only')+' · MapLibre');
    if (data.import) credit.append(' · Acquired '+data.import.acquired_at+' · Manifest SHA-256 '+data.import.manifest_sha);
  }

  $('resetMap').onclick = reset;
  $('clearMap').onclick = clear;
  $('loadMap').onclick = () => run('loadMap','Checking station availability…',async request => {
    const current = signal();
    const filters = {};
    if (map) {
      invalidate();
      const [from,to] = dateInputs;
      if (dateInputs.some(input => !input.value || !input.validity.valid) || from.value > to.value) {
        return 'Choose an ordered date range within the published period.';
      }
      Object.assign(filters,{bbox:bounds(), start:from.value, end:to.value});
    }
    const ticket = ++requestNumber;
    const data = await request('/gis/stations',{
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(filters)
    });
    if (current.aborted || ticket !== requestNumber) return;
    if (!map) {
      try {
        await open(data,current);
      } catch {
        if (!current.aborted) clear();
        throw Error('Station map unavailable. Check WebGL and retry.');
      }
    }
    if (current.aborted || ticket !== requestNumber || !map) return;
    display(data);
    return data.reason ? data.status + ' · ' + data.reason : '';
  });

  return {clear, resize:() => map?.resize()};
}
