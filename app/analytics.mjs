// All measurements and the signed difference come from the scoped API.
const $ = id => document.getElementById(id);
const endpoint = '/analytics/rainfall';
const months = new Intl.DateTimeFormat('en', {month:'long', timeZone:'UTC'});

function monthName(month) {
  return months.format(new Date(Date.UTC(2000, Number(month) - 1)));
}

function periodLabel(period) {
  return period.length === 4 ? period : monthName(period.slice(5)) + ' ' + period.slice(0,4);
}

export function rainfallPanel(run, signal, append, link) {
  const form = $('rainForm');
  const controls = $('rainControls');
  const frequency = $('rainFrequency');
  const result = $('rainResult');
  const evidence = $('rainProvenance');

  function side(letter) {
    const box = append($('rainPair'),'div','','rain-side');
    append(box,'div','Observation ' + letter,'eyebrow');
    function field(parent,label) {
      const select = append(append(parent,'label',label),'select','');
      select.id = 'rain' + letter + label;
      select.setAttribute('aria-label',label + ' ' + letter);
      return select;
    }
    const station = field(box,'Station');
    const dates = append(box,'div','','rain-pair');
    return {station,month:field(dates,'Month'),year:field(dates,'Year')};
  }

  const a = side('A'), b = side('B');
  const sides = [a,b];

  function resetResult() {
    result.replaceChildren();
    result.hidden = true;
    evidence.replaceChildren();
    $('rainStatus').textContent = '';
  }

  function clear() {
    resetResult();
    form.hidden = true;
    controls.disabled = false;
    $('rainLoad').hidden = false;
    frequency.value = 'monthly';
    $('rainIndicator').value = 'RAIN_TOTAL';
    frequency.onchange = null;
    for (const row of sides) {
      for (const input of Object.values(row)) input.replaceChildren();
    }
  }

  function fill(select, pairs, preferred) {
    select.replaceChildren();
    for (const [value,label] of pairs) select.add(new Option(label,value));
    if (pairs.some(([value]) => value === preferred)) select.value = preferred;
  }

  function populate(data) {
    const stations = data.stations.map(s => [s.code,s.name.replace(/ Station$/, '')]);
    fill(a.station,stations,'DUWS');
    fill(b.station,stations,'ADWS');
    const monthCodes = [...new Set(data.monthly.map(p => p.slice(5)))].sort();
    for (const row of sides) {
      fill(row.month,monthCodes.map(m => [m,monthName(m)]),'04');
    }
    frequency.onchange = () => {
      const monthly = frequency.value === 'monthly';
      const years = [...new Set(data[frequency.value].map(p => p.slice(0,4)))];
      for (const row of sides) {
        row.month.parentElement.hidden = !monthly;
        fill(row.year,years.map(y => [y,y]),row.year.value || '2024');
      }
    };
    frequency.onchange();
    form.hidden = false;
    $('rainLoad').hidden = true;
  }

  function load() {
    if ($('rainLoad').disabled || controls.disabled) return;
    clear();
    return run('rainLoad','Loading verified observations…',async request => {
      const current = signal();
      const data = await request(endpoint);
      if (current.aborted) return;
      if (data.status !== 'OK') return data.status + ' · ' + data.reason;
      populate(data);
    });
  }

  function observation(row) {
    const suffix = frequency.value === 'monthly' ? '-' + row.month.value : '';
    return {station:row.station.value,period:row.year.value + suffix};
  }

  function provenance(source) {
    const file = source.files[0];
    link(evidence,'FCSC · UAE.Stat',source.url);
    evidence.append(' · ' + source.source + ' · ');
    link(evidence,source.license,source.license_url);
    const details = append(evidence,'details','');
    append(details,'summary','Source and verification');
    append(details,'small',source.publisher + ' · ' + source.dataflow);
    append(details,'small',source.observation_period);
    append(details,'small','Acquired ' + file.acquired_at + ' · Non-spatial CSV');
    append(details,'small','SHA-256 ' + file.sha256);
    append(details,'small','Station names are shortened for display. Totals use the original OBS_VALUE field without rounding or aggregation.');
    link(details,'Reuse terms',source.terms_url);
  }

  function draw(data) {
    const diff = data.difference;
    const unit = value => data.unit === 'days' && Math.abs(Number(value)) === 1 ? 'day' : data.unit;
    const signed = (Number(diff) > 0 ? '+' : '') + diff + ' ' + unit(diff);
    append(result,'div','Difference · A minus B','eyebrow');
    append(result,'h2',signed);
    const maximum = Math.max(Number(data.first.value),Number(data.second.value));
    for (const [letter,row] of [['A',data.first],['B',data.second]]) {
      const bar = append(result,'div','','rain-bar');
      const heading = append(bar,'div','','layer');
      append(heading,'span',letter + ' · ' + row.station_name.replace(/ Station$/, ''));
      append(heading,'strong',row.value + ' ' + unit(row.value));
      if (maximum > 0) {
        const track = append(bar,'progress','');
        track.setAttribute('aria-hidden','true');
        track.max = maximum;
        track.value = Number(row.value);
      }
      append(bar,'small',periodLabel(row.period) + ' · ' + row.station + ' · CSV row ' + row.csv_row,'muted');
    }
    append(result,'small','Values retain their published precision. CSV row numbers include the header.','muted');
    const actions = append(result,'div','','toolbar');
    const save = append(actions,'button','Download report (JSON)');
    save.onclick = () => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
      const anchor = document.createElement('a');
      anchor.download = 'uaestat-comparison.json';
      anchor.href = url;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url),1000);
    };
    result.hidden = false;
    return '';
  }

  $('rainLoad').onclick = load;
  form.onchange = resetResult;
  $('rainSwap').onclick = () => {
    resetResult();
    for (const key of Object.keys(a)) [a[key].value,b[key].value] = [b[key].value,a[key].value];
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (controls.disabled) return;
    resetResult();
    const first = observation(a), second = observation(b);
    if (first.station === second.station && first.period === second.period) {
      $('rainStatus').textContent = 'Choose a different station or period for B.';
      return;
    }
    const current = signal();
    const body = JSON.stringify({indicator:$('rainIndicator').value,first,second});
    controls.disabled = true;
    try {
      await run('rainCompare','Comparing observations…',async request => {
        const data = await request(endpoint,{method:'POST',headers:{'Content-Type':'application/json'},body});
        if (current.aborted) return;
        if (data.source) provenance(data.source);
        if (data.status === 'OK') return draw(data);
        const gaps = (data.missing || []).map(r => r.station + ' · ' + periodLabel(r.period));
        return [data.status, ...gaps, data.reason].join(' · ');
      });
    } finally {
      if (!current.aborted) controls.disabled = false;
    }
  };
  return {clear,load};
}
