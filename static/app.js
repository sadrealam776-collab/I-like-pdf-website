/* LikePDF app install + friendly tool handling + carry homepage file to tools */
(function(){
'use strict';
var deferredPrompt=null;
if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(function(){});}
window.addEventListener('beforeinstallprompt',function(e){e.preventDefault();deferredPrompt=e;showAppLinks();});
window.addEventListener('appinstalled',function(){deferredPrompt=null;hideAppLinks();toast('LikePDF app installed. Open it from your home screen.','ok');});
function standalone(){return window.matchMedia('(display-mode: standalone)').matches||window.navigator.standalone;}
function showAppLinks(){document.querySelectorAll('.lp-app-link').forEach(function(el){el.style.display='';});}
function hideAppLinks(){document.querySelectorAll('.lp-app-link').forEach(function(el){el.style.display='none';});}
function toast(msg,kind){
  var t=document.createElement('div');t.className='lp-toast '+(kind||'');t.textContent=msg;
  document.body.appendChild(t);setTimeout(function(){t.classList.add('show');},20);
  setTimeout(function(){t.classList.remove('show');setTimeout(function(){t.remove();},350);},5200);
}
window.lpToast=toast;
function installApp(e){
  if(e)e.preventDefault();
  if(standalone()){toast('You are already using the LikePDF app.','ok');return;}
  if(deferredPrompt){deferredPrompt.prompt();deferredPrompt.userChoice.then(function(c){if(c.outcome==='accepted')hideAppLinks();deferredPrompt=null;});return;}
  var ios=/iphone|ipad|ipod/i.test(navigator.userAgent);
  showInstallHelp(ios);
}
window.lpInstallApp=installApp;
function showInstallHelp(ios){
  var old=document.getElementById('lpInstallModal');if(old)old.remove();
  var m=document.createElement('div');m.id='lpInstallModal';m.className='lp-modal-bg';
  m.innerHTML='<div class="lp-modal" role="dialog" aria-label="Install LikePDF app">'+
   '<div class="lp-modal-badge">PDF</div><h2>Install the free LikePDF App</h2>'+
   '<p>All PDF &amp; image tools on your home screen. No Play Store download, no sign-up.</p>'+
   (ios?'<ol><li>Tap the <b>Share</b> button in Safari</li><li>Tap <b>Add to Home Screen</b></li><li>Tap <b>Add</b> — done!</li></ol>'
       :'<ol><li>Tap the browser <b>menu (⋮)</b></li><li>Tap <b>Install app</b> or <b>Add to Home screen</b></li><li>Tap <b>Install</b> — done!</li></ol>')+
   '<button class="lp-modal-btn" type="button">Got it</button></div>';
  document.body.appendChild(m);
  m.querySelector('button').onclick=function(){m.remove();};
  m.onclick=function(ev){if(ev.target===m)m.remove();};
}
document.addEventListener('click',function(e){
  var a=e.target.closest?e.target.closest('.lp-app-link'):null;
  if(a)installApp(e);
});
document.addEventListener('DOMContentLoaded',function(){
  if(standalone())hideAppLinks();
  if(new URLSearchParams(location.search).get('app')==='install')setTimeout(function(){installApp();},400);
  setupToolForms();setupPendingFile();
});

/* ---- carry file chosen on homepage into the chosen tool (IndexedDB) ---- */
function idb(){return new Promise(function(res,rej){
  var r=indexedDB.open('likepdf',1);
  r.onupgradeneeded=function(){r.result.createObjectStore('files');};
  r.onsuccess=function(){res(r.result);};r.onerror=function(){rej(r.error);};
});}
function savePending(file){
  if(!window.indexedDB)return;
  idb().then(function(db){var tx=db.transaction('files','readwrite');
    tx.objectStore('files').put({name:file.name,type:file.type,blob:file,at:Date.now()},'pending');}).catch(function(){});
}
function loadPending(){
  if(!window.indexedDB)return Promise.resolve(null);
  return idb().then(function(db){return new Promise(function(res){
    var q=db.transaction('files').objectStore('files').get('pending');
    q.onsuccess=function(){res(q.result||null);};q.onerror=function(){res(null);};
  });}).catch(function(){return null;});
}
window.lpLoadPendingFile=loadPending;
function setupPendingFile(){
  var hero=document.getElementById('heroFileInput');
  if(hero)hero.addEventListener('change',function(){if(hero.files[0])savePending(hero.files[0]);});
  if(location.pathname==='/')return;
  loadPending().then(function(rec){
    if(!rec||Date.now()-rec.at>30*60*1000)return;
    var input=document.querySelector('form[action^="/api/"] input[type=file],#unlockForm input[type=file],#atsForm input[type=file],#ph');
    if(!input||input.files.length)return;
    var accept=(input.getAttribute('accept')||'').toLowerCase();
    var ext='.'+(rec.name.split('.').pop()||'').toLowerCase();
    if(accept&&accept.indexOf(ext)===-1&&accept.indexOf('image/*')===-1)return;
    try{
      var dt=new DataTransfer();dt.items.add(new File([rec.blob],rec.name,{type:rec.type}));
      input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
      toast('Your file "'+rec.name+'" is ready here — just tap the button.','ok');
    }catch(e){}
  });
}

/* ---- friendly tool form handling: progress, success, clear errors ---- */
function fmtSize(n){if(n<1024)return n+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';return (n/1048576).toFixed(2)+' MB';}
function setupToolForms(){
  document.querySelectorAll('form[action^="/api/"]').forEach(function(form){
    var status=document.createElement('div');status.className='lp-status';status.setAttribute('aria-live','polite');
    form.appendChild(status);
    form.querySelectorAll('input[type=file]').forEach(function(input){
      input.addEventListener('change',function(){
        var names=[].map.call(input.files,function(f){return f.name+' ('+fmtSize(f.size)+')';}).join(', ');
        if(names){status.className='lp-status info';status.textContent='Selected: '+names;}
      });
    });
    form.addEventListener('submit',function(e){
      e.preventDefault();
      var btn=form.querySelector('button[type=submit],input[type=submit]');
      var oldText=btn?btn.innerHTML:'';
      var files=form.querySelectorAll('input[type=file]');
      for(var i=0;i<files.length;i++){for(var j=0;j<files[i].files.length;j++){
        if(files[i].files[j].size>35*1024*1024){
          status.className='lp-status error';
          status.textContent='This file is larger than 35 MB. Please choose a smaller file.';return;
        }}}
      if(btn){btn.disabled=true;btn.innerHTML='⏳ Working… please wait';}
      status.className='lp-status info';status.textContent='Processing your file on our server…';
      fetch(form.action,{method:'POST',body:new FormData(form)})
      .then(function(res){
        if(!res.ok)return res.text().then(function(t){
          var msg='Something went wrong. Please check your file and try again.';
          try{msg=JSON.parse(t).error||msg;}catch(e){if(t&&t.length<220)msg=t;}
          throw new Error(msg);
        });
        var disp=res.headers.get('content-disposition')||'';
        var m=disp.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i);
        var name=m?decodeURIComponent(m[1]):'likepdf-result';
        return res.blob().then(function(blob){return {blob:blob,name:name};});
      })
      .then(function(out){
        var url=URL.createObjectURL(out.blob);
        var a=document.createElement('a');a.href=url;a.download=out.name;
        document.body.appendChild(a);a.click();a.remove();
        status.className='lp-status ok';
        status.innerHTML='✅ Success! <b>'+out.name+'</b> ('+fmtSize(out.blob.size)+') downloaded. '+
          '<a href="'+url+'" target="_blank" rel="noopener">Open result</a> · '+
          '<a href="'+url+'" download="'+out.name+'">Download again</a>';
      })
      .catch(function(err){
        status.className='lp-status error';
        status.textContent='⚠️ '+(err.message||'Network error. Check your internet and try again.');
      })
      .finally(function(){if(btn){btn.disabled=false;btn.innerHTML=oldText;}});
    });
  });
}
})();

/* ---- Header home symbol + all-tools sidebar ---- */
(function(){
'use strict';
function initSidebar(){
  var btn=document.getElementById('lpMenuBtn'),side=document.getElementById('lpSidebar'),
      overlay=document.getElementById('lpSideOverlay'),closeBtn=document.getElementById('lpSideClose'),
      search=document.getElementById('lpSideSearch'),empty=document.getElementById('lpSideEmpty');
  if(!btn||!side||!overlay)return;
  function open(){side.classList.add('open');side.setAttribute('aria-hidden','false');
    overlay.hidden=false;btn.setAttribute('aria-expanded','true');
    document.body.classList.add('lp-side-open');if(search)search.focus();}
  function close(){side.classList.remove('open');side.setAttribute('aria-hidden','true');
    overlay.hidden=true;btn.setAttribute('aria-expanded','false');
    document.body.classList.remove('lp-side-open');btn.focus();}
  btn.addEventListener('click',open);
  overlay.addEventListener('click',close);
  if(closeBtn)closeBtn.addEventListener('click',close);
  document.addEventListener('keydown',function(e){
    if(e.key==='Escape'&&side.classList.contains('open'))close();});
  side.querySelectorAll('.lp-side-link').forEach(function(a){
    a.addEventListener('click',function(){side.classList.remove('open');overlay.hidden=true;
      document.body.classList.remove('lp-side-open');});});
  if(search)search.addEventListener('input',function(){
    var q=search.value.trim().toLowerCase(),any=false;
    side.querySelectorAll('.lp-side-group').forEach(function(g){
      var shown=0;
      g.querySelectorAll('.lp-side-link').forEach(function(a){
        var hit=!q||a.textContent.toLowerCase().indexOf(q)>-1;
        a.style.display=hit?'':'none';if(hit)shown++;});
      g.style.display=shown?'':'none';if(shown)any=true;});
    if(empty)empty.hidden=any;});
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initSidebar);
else initSidebar();
})();
