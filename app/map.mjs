// MapLibre loads scoped stations and optional NASA imagery through the local API.
const $ = id => document.getElementById(id);
const empty = {type:'FeatureCollection', features:[]};
const fit = {padding:{left:32,right:62,top:38,bottom:60}, animate:false};
const noaa = 'noaa-ghcnh-stations';

export function stationMap(run, signal) {
  const offline = document.documentElement.dataset.mode === 'offline';
  const atlas = JSON.parse(document.documentElement.dataset.atlas);
  let map, Marker, original, period, requestNumber = 0;
  const markers = [];
  const dateInputs = [$('mapFrom'), $('mapTo')];
  const source = $('mapSource');

  const imagery = $('imagery');
  let library, refreshTimer, globeCenter;

  function globeCamera() {
    const frame = $('mapFrame');
    const diameter = Math.min(frame.clientWidth,frame.clientHeight)*0.91;
    const zoom = Math.max(0, Math.log2(diameter*Math.PI/512));
    return {center:globeCenter,zoom,bearing:0};
  }

  function tileFailure() {
    if (!map || !imagery.checked) return;
    $('tileStatus').textContent = offline
      ? 'Local NASA tiles are missing or incomplete. Check the offline pack. Stations remain available.'
      : 'NASA imagery unavailable or incomplete. Station data is independent.';
    $('retryTiles').hidden = false;
  }

  function updateTiles() {
    $('globeView').disabled = !imagery.checked;
    $('globeView').title = imagery.checked ? 'Show the world' : 'Enable NASA Blue Marble to view the globe';
    $('tileStatus').textContent = '';
    $('tileCredit').hidden = !map || !imagery.checked;
    $('retryTiles').hidden = true;
    if (!map?.getLayer('locations')) return;
    for (const id of ['regional','earth']) {
      if (map.getLayer(id)) map.removeLayer(id);
      if (map.getSource(id)) map.removeSource(id);
    }
    if (!imagery.checked) return;
    $('tileStatus').textContent = 'Loading NASA imagery…';
    function raster(id, options) {
      map.addSource(id, {
        type:'raster', tiles:['geointel://earth/{z}/{x}/{y}'], tileSize:256, ...options
      });
      map.addLayer({id,type:'raster',source:id,paint:{
        'raster-fade-duration':160, 'raster-brightness-max':0.9
      }},'locations');
    }
    raster('earth',{minzoom:0,maxzoom:offline ? atlas.world : atlas.detail});
    if (offline) raster('regional',{minzoom:atlas.world + 1,maxzoom:atlas.detail,bounds:atlas.bounds});
  }

  imagery.onchange = updateTiles;
  $('retryTiles').onclick = updateTiles;

  function clearSelection() {
    for (const marker of markers.splice(0)) marker.remove();
    $('selectedStation').hidden = true;
    $('selectedStation').textContent = '';
    if (map?.getLayer('locations')) {
      map.setPaintProperty('locations','circle-color','#80e5dc');
      map.setPaintProperty('locations','circle-radius',6);
    }
  }

  function selectStation(id) {
    const buttons = $('stationList').querySelectorAll('button');
    for (const button of buttons) {
      const selected = button.dataset.station === String(id);
      button.setAttribute('aria-pressed',String(selected));
      if (!selected) continue;
      const match = ['==',['to-string',['get','station_id']],String(id)];
      map.setPaintProperty('locations','circle-color',['case',match,'#ffcf80','#80e5dc']);
      map.setPaintProperty('locations','circle-radius',['case',match,9,6]);
      $('selectedStation').textContent = button.firstChild.textContent + ' · ' + id + (button.dataset.nearest || '');
      $('selectedStation').hidden = false;
    }
  }

  function notice(title, hint) {
    $('mapTitle').textContent = title;
    $('mapHint').textContent = hint;
    $('mapNotice').hidden = !title;
  }

  function clear() {
    requestNumber++;
    clearSelection();
    clearTimeout(refreshTimer);
    const previous = map;
    map = null;
    previous?.remove();
    library?.removeProtocol('geointel');
    library = globeCenter = null;
    updateTiles();
    $('loadMap').hidden = false;
    $('stationMap').classList.remove('distant');
    original = period = null;
    for (const id of ['stationMap','mapFilters','clearMap','resetMap','stationList']) $(id).hidden = true;
    for (const id of ['stationList','mapBounds','mapStatus','mapCredit']) $(id).replaceChildren();
    for (const input of dateInputs) input.value = '';
    $('loadMap').textContent = 'Open station map';
    $('stationState').textContent = 'No layer loaded';
    notice('Map workspace','Explore the globe or open the station map to focus on the UAE.');
  }

  function bounds() {
    const b = map.getBounds();
    // The API accepts a non-wrapping box. At the date line use the side
    // containing the published UAE layer, even after a full rotation.
    let west = b.getWest(), east = b.getEast();
    if (east < west) east += 360;
    if (east-west >= 360) { west = -180; east = 180; }
    else {
      const shift = 360*Math.round(((globeCenter?.lng ?? 0) - (west+east)/2)/360);
      if (west+shift < 180 && east+shift > -180) {west += shift; east += shift;}
    }
    return [Math.max(-180,west),Math.max(-90,b.getSouth()),Math.min(180,east),Math.min(90,b.getNorth())];
  }

  function showBounds() {
    const [w,s,e,n] = bounds().map(v => v.toFixed(4));
    $('mapBounds').textContent = 'Zoom ' + map.getZoom().toFixed(1) + ' · ' + w + '° to ' + e + '° longitude · ' + s + '° to ' + n + '° latitude';
    $('stationMap').classList.toggle('distant',map.getZoom()<5);
  }

  function invalidate(moving=false) {
    if (!map?.getSource('stations')) return;
    clearTimeout(refreshTimer);
    requestNumber++;
    clearSelection();
    map.getSource('stations').setData(empty);
    $('stationList').replaceChildren();
    $('stationList').hidden = true;
    $('stationState').textContent = 'Filter changed';
    $('mapStatus').textContent = '';
    notice(moving ? '' : 'Filters changed','Select Search this area to refresh station records.');
  }

  function moved() {
    showBounds();
    if (!original) return;
    invalidate(true);
    refreshTimer = setTimeout(() => load(false),400);
  }

  function imageryStatus() {
    if (!imagery.checked || !$('retryTiles').hidden) return;
    const [west,south,east,north] = atlas.bounds;
    const {lng,lat} = map.getCenter();
    const regional = lng >= west && lng <= east && lat >= south && lat <= north;
    let message = 'Drag to explore · Scroll, pinch or use + and − to zoom.';
    if (offline && !regional && map.getZoom() > atlas.world) {
      message = 'Enlarged world overview · Offline detail is available around the UAE.';
    } else if (map.getZoom() > atlas.detail - 1) {
      message = 'Enlarged imagery · no additional detail at this zoom.';
    }
    $('tileStatus').textContent = message;
  }

  function reset() {
    dateInputs.forEach((input,i) => { input.value = period[i]; });
    map.fitBounds(original,fit);
    moved();
  }

  async function open(data, current, ticket, request, world) {
    const lib = await import('/vendor/maplibre/maplibre-gl.mjs');
    if (current.aborted || ticket !== requestNumber) return;
    lib.setWorkerUrl(new URL('/vendor/maplibre/maplibre-gl-worker.mjs',location.origin).href);
    lib.setWorkerCount(1);
    Marker = lib.Marker;
    library = lib;
    // Keep authorization inside the existing session request function.
    lib.addProtocol('geointel',async ({url},controller) => {
      const match = /^geointel:\/\/earth\/(\d+\/\d+\/\d+)$/.exec(url);
      if (!match || current.aborted) throw Error('Invalid tile request');
      const data = await request('/gis/basemap/'+match[1]+'.jpeg',{signal:controller.signal});
      return {data};
    });
    original = data.viewport;
    period = data.source.metadata.time_extent;
    $('stationMap').hidden = false;
    if (original) globeCenter = lib.LngLatBounds.convert(original).getCenter();
    map = new lib.Map({
      container:'stationMap', ...(world ? globeCamera() : {bounds:original,fitBoundsOptions:fit}),
      attributionControl:false, renderWorldCopies:false, dragRotate:false, pitchWithRotate:false,
      minZoom:0, maxZoom:17, maxPitch:0, fadeDuration:0,
      style:{version:8,projection:{type:'globe'},
        sky:{'atmosphere-blend':['interpolate',['linear'],['zoom'],0,1,4,0.85,6,0]},
        sources:{stations:{type:'geojson',data:empty}},
        layers:[{id:'locations',type:'circle',source:'stations',paint:{
          'circle-radius':6,'circle-color':'#80e5dc','circle-stroke-width':2,'circle-stroke-color':'#071726'
        }}]}
    });
    const instance = map;
    globeCenter ??= instance.getCenter();
    map.getCanvas().setAttribute('aria-label','Station map. Use arrow keys to pan and plus or minus to zoom.');
    map.addControl(new lib.NavigationControl({showCompass:false}),'top-right');
    await new Promise((resolve,reject) => {
      const timer = setTimeout(() => reject(Error('Map load timeout')),15000);
      const finish = () => {clearTimeout(timer); resolve();};
      instance.once('load',finish);
      instance.once('remove',finish);
      instance.on('error', event => {
        if (instance !== map) return;
        if (['earth','regional'].includes(event.sourceId) || event.tile) {
          tileFailure();
          return;
        }
        clearTimeout(timer);
        reject(Error('Rendering failed'));
        clear();
        $('mapStatus').textContent = 'Station map unavailable. Check WebGL and retry.';
      });
    });
    if (current.aborted || instance !== map) return;
    $('clearMap').hidden = false;
    for (const id of ['mapFilters','resetMap','loadMap']) $(id).hidden = !original;
    dateInputs.forEach((input,i) => {
      [input.min,input.max] = period;
      input.value = period[i];
      input.onchange = () => invalidate();
    });
    $('loadMap').textContent = 'Search this area';
    map.on('click','locations',e => selectStation(e.features[0].properties.station_id));
    map.on('mouseenter','locations',() => instance.getCanvas().style.cursor = 'pointer');
    map.on('mouseleave','locations',() => instance.getCanvas().style.cursor = '');
    map.on('moveend',() => { if (map === instance) moved(); });
    map.on('sourcedataloading', event => {
      if (instance === map && ['earth','regional'].includes(event.sourceId) && imagery.checked && $('retryTiles').hidden) {
        $('tileStatus').textContent = 'Loading NASA imagery…';
      }
    });
    map.on('idle',() => { if (instance === map) imageryStatus(); });
    updateTiles();
    showBounds();
    $('mapFrame').scrollIntoView({block:'nearest'});
  }

  function display(data) {
    const {features} = data.collection;
    map.getSource('stations').setData(data.collection);
    const list = $('stationList');
    list.replaceChildren();
    list.hidden = !features.length;
    for (const {properties,geometry} of features) {
      const item = document.createElement('button');
      item.type = 'button';
      item.setAttribute('aria-pressed','false');
      item.dataset.station = properties.station_id;
      item.textContent = properties.name;
      if (data.source.id === noaa) {
        // The reviewed historical ICAO identifier is the suffix of each accepted ID.
        const code = properties.station_id.slice(-4);
        const peer = data.nearest?.[properties.station_id];
        if (peer) item.dataset.nearest = ' · Nearest match ' + peer.station_id.slice(-4) +
          ' · ' + (peer.metres/1000).toFixed(2) + ' km geodesic';
        const label = document.createElement('span');
        label.className = 'station-code';
        label.textContent = code;
        label.setAttribute('aria-hidden','true');
        const pos = map.project(geometry.coordinates);
        const below = pos.y < 36 || markers.some(marker => {
          const other = map.project(marker.getLngLat());
          return Math.abs(pos.x-other.x)<54 && Math.abs(pos.y-other.y)<24;
        });
        markers.push(new Marker({element:label,anchor:below?'top':'bottom',offset:[0,below?10:-10]})
          .setLngLat(geometry.coordinates).addTo(map));
        item.textContent += ' · ' + code;
      }
      const date = document.createElement('small');
      date.textContent = 'Last report · ' + properties.observed_on;
      item.append(date);
      item.onclick = () => selectStation(properties.station_id);
      list.append(item);
    }
    $('stationState').textContent = features.length ? features.length + ' matching stations' : 'INSUFFICIENT_DATA';
    if (features.length) notice('', '');
    else notice('No station points','Pan or zoom to select an area.');
    const credit = $('mapCredit');
    function link(url,label) {
      const node = document.createElement('a');
      node.href = url;
      node.rel = 'noopener noreferrer';
      node.target = '_blank';
      node.textContent = label;
      return node;
    }
    if (data.source.id === noaa) {
      const meta = data.source.metadata;
      credit.replaceChildren(link(data.source.url,'NOAA NCEI · GHCNh'), ' · ',
        link(meta.history_url,'Station histories'), ' · ',link(meta.geometry_url,'NOAA NWS · AWC points'),
        ' · MapLibre. UTC report dates only. Select a point or station to identify it. No rainfall values or flood extents.');
    } else {
      credit.replaceChildren(link(data.source.url,'FGIC · Union Atlas, layer 50'),' · '+period.join(' – ')+' · '+(data.import ? 'Latest matching date per station' : 'Metadata only')+' · MapLibre');
    }
    if (data.import) {
      const details = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Source verification';
      details.append(summary,'Acquired '+data.import.acquired_at+' · Manifest SHA-256 '+data.import.manifest_sha);
      credit.append(details);
    }
  }

  source.onchange = clear;
  $('resetMap').onclick = reset;
  $('clearMap').onclick = clear;
  $('globeView').onclick = () => {
    if (map) map.jumpTo(globeCamera());
    else if (!$('loadMap').disabled) load(true);
  };
  $('loadMap').onclick = () => load(false);
  function load(world) {
    clearTimeout(refreshTimer);
    return run('loadMap',map ? '' : 'Checking station availability…',async request => {
      const current = signal();
      const filters = {source_id:source.value};
      if (map) {
        invalidate(true);
        const [from,to] = dateInputs;
        if (dateInputs.some(input => !input.value || !input.validity.valid) || from.value > to.value) {
          return 'Choose an ordered date range within the published period.';
        }
        Object.assign(filters,{bbox:bounds(), start:from.value, end:to.value});
      }
      const ticket = ++requestNumber;
      let data;
      try {
        $('stationState').textContent = 'Checking station availability…';
        data = await request('/gis/stations',{
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(filters)
        });
      } catch (error) {
        if (current.aborted || ticket !== requestNumber) return;
        $('stationState').textContent = 'Stations unavailable';
        throw error;
      }
      if (current.aborted || ticket !== requestNumber) return;
      if (!data.viewport && !world) {
        clear();
        $('stationState').textContent = 'INSUFFICIENT_DATA';
        notice('No station points',data.reason);
        return data.status + ' · ' + data.reason;
      }
      if (!map) {
        try {
          await open(data,current,ticket,request,world);
        } catch {
          if (!current.aborted && ticket === requestNumber) clear();
          throw Error('Station map unavailable. Check WebGL and retry.');
        }
      }
      if (current.aborted || ticket !== requestNumber || !map) return;
      if (!data.viewport) {
        $('stationState').textContent = 'INSUFFICIENT_DATA';
        notice('','');
        return data.status + ' · ' + data.reason;
      }
      display(data);
      return data.reason ? data.status + ' · ' + data.reason : '';
    });
  }

  return {clear, resize:() => map?.resize()};
}
