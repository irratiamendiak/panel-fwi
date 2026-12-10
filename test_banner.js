const fs = require('fs'), vm = require('vm');
const av = JSON.parse(fs.readFileSync('/home/claude/real/docs/data/avisos.json', 'utf8'));
const code = fs.readFileSync('banner.js', 'utf8');
function cargar(lang){
  const ctx = {window: {LANG: lang}, document: {getElementById: () => null}, setInterval(){}, fetch(){ return Promise.reject(); }, Math, Date, Object, Number, String, JSON, Array};
  vm.createContext(ctx); vm.runInContext(code, ctx); return ctx.window.FWI_AVISOS.vista;
}
const ahora = new Date('2026-12-06T09:50:00+01:00');
for (const lang of ['eu', 'es']){
  const vista = cargar(lang);
  console.log('=== ' + lang);
  let v = vista(av, ahora); console.log('nivel', v.nivel, '| tab', v.tabInicial, '| hora', v.hora, '\n T:', v.titulo, '\n D:', v.detalle, '\n P:', v.previsto);
  console.log(' filas v/l/f:', v.filas.v.length, v.filas.l.length, v.filas.f.length, '| 1ª viento:', JSON.stringify(v.filas.v[0].txt), v.filas.v[0].lim);
  // verde
  const verde = JSON.parse(JSON.stringify(av)); verde.resumen.viento.nivel = verde.resumen.lluvia.nivel = 0; verde.resumen.fuego = {nivel: 0, prevision: []};
  verde.viento.forEach(r => { r.nivel_hoy = 0; r.racha_hoy = 30; r.sector_hoy = 'HM'; }); verde.lluvia.forEach(r => { r.nivel = r.nivel_24h = r.nivel_1h = 0; r.acum_24h = 12.4; });
  v = vista(verde, ahora); console.log(' VERDE ->', v.titulo, '|', v.detalle, '| nivel', v.nivel);
  // gris: sin datos / antiguo
  v = vista(null, ahora); console.log(' GRIS(null) ->', v.titulo, '|', v.detalle);
  const viejo = JSON.parse(JSON.stringify(av)); viejo.actualizado = '2026-12-06T07:05:00+01:00';
  v = vista(viejo, ahora); console.log(' GRIS(viejo) ->', v.titulo, '|', v.detalle);
}
