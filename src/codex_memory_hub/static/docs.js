const basePath=document.querySelector('meta[name="cmh-base-path"]')?.content||'';
const container=document.querySelector('#api-endpoints');
let operations=[];
const esc=value=>{const node=document.createElement('div');node.textContent=String(value??'');return node.innerHTML};
function render(query=''){const needle=query.toLowerCase();const rows=operations.filter(item=>`${item.method} ${item.path} ${item.summary}`.toLowerCase().includes(needle));container.innerHTML=rows.length?rows.map(item=>`<article class="api-operation"><span class="http-method ${item.method.toLowerCase()}">${item.method}</span><code>${esc(item.path)}</code><strong>${esc(item.summary||item.operationId||'')}</strong><p>${esc(item.description||'')}</p></article>`).join(''):'<div class="empty">Операции не найдены.</div>'}
fetch(`${basePath}/openapi.json`).then(response=>response.json()).then(schema=>{for(const [path,methods] of Object.entries(schema.paths||{}))for(const [method,operation] of Object.entries(methods))if(['get','post','patch','delete','put'].includes(method))operations.push({path,method:method.toUpperCase(),...operation});render()}).catch(error=>container.innerHTML=`<div class="empty">${esc(error.message)}</div>`);
document.querySelector('#docs-search').onsubmit=event=>{event.preventDefault();render(document.querySelector('#docs-query').value)};
