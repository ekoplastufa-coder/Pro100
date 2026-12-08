INDEX_HTML = """<!doctype html><html lang="ru"><meta charset="utf-8"><title>Этикетки WB FBS</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font:16px system-ui;max-width:960px;margin:2rem auto;padding:0 1rem;color:#222}
input,button{font:inherit;padding:.5rem}button{cursor:pointer;margin:.25rem}
pre{background:#f4f4f6;padding:1rem;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
section{border-top:1px solid #ddd;margin-top:1rem;padding-top:.5rem}small{display:block;margin:.5rem 0}</style>
<h1>Этикетки Wildberries FBS</h1>
<p>Выгрузка существующей поставки. Сервис не создаёт поставки и не переводит заказы в отгрузку.</p>
<p>PDF со стикерами и общим QR собирается из исходных изображений API WB без изменения кодов.
Это не оригинальный PDF встроенной печати. Оригинальный товарный PDF можно загрузить отдельно;
его соответствие заказам требует проверки.</p>
<section><label>Ключ сервиса (EXPORT_AUTH_TOKEN)
<input id="tok" type="password" autocomplete="off" size="36"></label>
<small>Это ключ приложения, не токен Wildberries. Токен WB уже хранится на сервере.
Ключ используется только на этой странице; не отправляйте его в чат.</small></section>
<section><label>Номер поставки <input id="sup" size="24" placeholder="WB-GI-1234567"></label>
<label><input type="checkbox" id="pdf" checked> Подготовить PDF 58×40 мм</label>
<button id="export">Выгрузить поставку</button>
<button id="refresh">Показать выгрузки</button><div id="out"></div></section>
<section><h2>Результат проверки</h2><pre id="res">Выгрузка не запущена.</pre></section>
<section><h2>Передача PDF в чат</h2>
<small>Кнопка передачи создаёт временный доступ только к файлам выбранной выгрузки.
Служебные данные ниже действуют до 5 минут и используются агентом для скачивания по HTTPS.
Не публикуйте их и не отправляйте третьим лицам. Ключ сервиса и токен WB сюда не включаются.</small>
<pre id="handoff">Передача не подготовлена.</pre><button id="clear">Убрать данные передачи</button></section>
<script>
const $=id=>document.getElementById(id);
const kinds={derived_pdf:['Стикеры отправлений','WB_stickers_58x40.pdf'],
 supply_qr_pdf:['Общий QR поставки','WB_supply_QR_58x40.pdf'],
 product_pdf:['Товарный PDF (соответствие не проверено)','WB_product_labels_58x40.pdf']};
const paths={derived_pdf:'derived/DERIVED_from_api_png_58x40_stickers.pdf',
 supply_qr_pdf:'derived/DERIVED_supply_qr_58x40.pdf',product_pdf:'product_labels/UPLOADED_UNVERIFIED_product_labels.pdf'};
let clearTimer;
const show=o=>$('res').textContent=typeof o==='string'?o:JSON.stringify(o,null,2);
function clearHandoff(){clearTimeout(clearTimer);$('handoff').textContent='Передача не подготовлена.'}
async function api(path,options={}){
 const r=await fetch(path,{...options,cache:'no-store',headers:{Authorization:'Bearer '+$('tok').value,...(options.headers||{})}});
 if(!r.ok){let code='HTTP '+r.status;try{const e=await r.json();code=e.error||code}catch(e){}
  throw Error(code==='unauthorized'?'Не принят ключ сервиса. Нужен EXPORT_AUTH_TOKEN, не токен WB.':code)}return r;
}
async function guarded(button,work){button.disabled=true;try{await work()}catch(e){show(e.message||'Ошибка выгрузки')}finally{button.disabled=false}}
async function manifest(eid){return (await api('/api/exports/'+encodeURIComponent(eid))).json()}
async function transfer(eid,kind){return (await api('/api/exports/'+encodeURIComponent(eid)+'/transfer',{
 method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({file:kind,ttl_seconds:300})})).json()}
async function handoff(eid){
 clearHandoff();const m=await manifest(eid), transfers=[];
 for(const [kind,path] of Object.entries(paths))if(m.files[path])transfers.push({kind,...await transfer(eid,kind)});
 if(!transfers.length)throw Error('Нет готовых PDF. Включите подготовку PDF и повторите выгрузку существующей поставки.');
 $('handoff').textContent=JSON.stringify({version:1,export:m,transfers},null,2);
 clearTimer=setTimeout(clearHandoff,Math.min(...transfers.map(t=>t.expires_in_seconds))*1000);
 show('Подготовлена передача '+transfers.length+' PDF. Файлы ещё не прикреплены к чату.');
}
async function download(eid,kind){
 const t=await transfer(eid,kind),r=await api(t.path,{headers:{Authorization:'Bearer '+t.secret}});
 const blob=await r.blob(),a=document.createElement('a'),u=URL.createObjectURL(blob);
 a.href=u;a.download=kinds[kind][1];document.body.append(a);a.click();a.remove();
 setTimeout(()=>URL.revokeObjectURL(u),60000);
 show('Скачивание PDF запущено в браузере. Прикрепление в чат проверяется отдельно.');
}
async function list(){
 const d=await (await api('/api/exports')).json(),o=$('out');o.textContent='';
 for(const e of d.exports){const row=document.createElement('section');
  const title=document.createElement('strong');title.textContent=e.supply_id;row.append(title);
  const info=document.createElement('small');info.textContent=e.export_id+' · '+e.status;row.append(info);
  const button=(text,work)=>{const b=document.createElement('button');b.textContent=text;
   b.onclick=()=>guarded(b,work);row.append(b);return b};
  button('Проверить состав',async()=>show(await manifest(e.export_id)));
  button('Подготовить передачу PDF в чат',()=>handoff(e.export_id));
  for(const [kind,value]of Object.entries(kinds))button('Скачать: '+value[0],()=>download(e.export_id,kind));
  const label=document.createElement('label');label.textContent='Загрузить оригинальный товарный PDF WB: ';
  const f=document.createElement('input');f.type='file';f.accept='application/pdf';
  f.onchange=async()=>{f.disabled=true;try{if(!f.files[0])return;
   show(await (await api('/api/exports/'+encodeURIComponent(e.export_id)+'/product-labels',{
    method:'POST',headers:{'Content-Type':'application/pdf'},body:f.files[0]})).json());
   clearHandoff();}catch(error){show(error.message)}finally{f.disabled=false}};
  label.append(f);row.append(label);o.append(row);
 }
}
$('export').onclick=()=>guarded($('export'),async()=>{
 clearHandoff();const m=await(await api('/api/exports',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({supply_id:$('sup').value.trim(),make_pdf:$('pdf').checked})})).json();show(m);await list();
});
$('refresh').onclick=()=>guarded($('refresh'),list);
$('clear').onclick=clearHandoff;
$('tok').oninput=clearHandoff;
</script></html>"""

