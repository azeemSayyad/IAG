/* DMI forms card — Add Deal (after Log Sale), My Deals, All Deals (owner's spec, 2026-12-16).
 *
 *   DMI.mount(el, {dealId})        the card for a saved deal (its whole application)
 *   DMI.mount(el, {locked:true})   greyed-out card before the sale is logged
 *   DMI.editSignature()            change my saved signature (Settings)
 *
 * Click a form -> (which person, if several) -> (my signature, first time only) ->
 * (pop-up: income / SSN last 4 / DOB — only what the deal lacks) -> the server fills
 * the PDF and it downloads (GET …/dmi/<form>.pdf?token=, Content-Disposition:
 * attachment, so iPad Safari saves it to Files › Downloads). Rules live in
 * app/compliance/dmi.py; this file only asks and shows.
 */
(function(){
  'use strict';
  if (window.DMI) return;

  var FONTS = [   // the signature styles (Google Fonts, loaded on first use)
    { key:'dancing', label:'Style 1', css:'"Dancing Script"', size:58 },
    { key:'vibes',   label:'Style 2', css:'"Great Vibes"',    size:64 },
    { key:'allura',  label:'Style 3', css:'"Allura"',         size:66 }
  ];
  var CSS = ''
    + '.dmi-card{border:2px dashed #16A34A;border-radius:14px;padding:24px 28px;background:#fff;color:#0F172A;position:relative}'
    + '.dmi-card.locked{opacity:.5;filter:grayscale(1);pointer-events:none;border-color:#94A3B8}'
    + '.dmi-new{position:absolute;top:-11px;right:14px;background:#16A34A;color:#fff;font-size:.66rem;font-weight:800;letter-spacing:.06em;padding:3px 10px;border-radius:999px}'
    + '.dmi-eyebrow{font-size:.7rem;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:#1E3A8A}'
    + '.dmi-title{font-size:1.15rem;font-weight:800;margin:4px 0 2px}'
    + '.dmi-sub{font-size:.85rem;color:#64748B;margin:0 0 16px}'
    + '.dmi-btns{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}'
    + '@media(max-width:560px){.dmi-btns{grid-template-columns:1fr}}'
    + '.dmi-btn{border:none;border-radius:10px;background:#1E3A8A;color:#fff;padding:12px 10px;font:inherit;font-weight:700;cursor:pointer;line-height:1.25}'
    + '.dmi-btn small{display:block;font-weight:500;font-size:.72rem;opacity:.8;margin-top:3px}'
    + '.dmi-btn[disabled]{opacity:.6;cursor:wait}'
    + '.dmi-foot{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-top:14px;font-size:.78rem;color:#64748B}'
    + '.dmi-link{background:none;border:none;color:#1E3A8A;font:inherit;font-weight:600;cursor:pointer;padding:0}'
    + '.dmi-hist{list-style:none;margin:8px 0 0;padding:0;font-size:.78rem;color:#64748B}'
    + '.dmi-ov{position:fixed;inset:0;background:rgba(15,23,42,.55);display:flex;align-items:center;justify-content:center;z-index:100000;padding:16px}'
    + '.dmi-m{background:#fff;color:#0F172A;border-radius:14px;padding:20px 22px;width:100%;max-width:440px;box-shadow:0 20px 50px rgba(0,0,0,.3);font-family:Inter,system-ui,sans-serif}'
    + '.dmi-m h3{margin:0 0 4px;font-size:1.1rem}.dmi-m .for{font-size:.85rem;color:#64748B;margin:0 0 14px}'
    + '.dmi-m label{display:block;font-size:.7rem;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:#475569;margin:12px 0 6px}'
    + '.dmi-m input[type=text]{width:100%;box-sizing:border-box;height:44px;border:1.5px solid #1E3A8A;border-radius:10px;padding:0 12px;font:inherit;font-size:1rem}'
    + '.dmi-money{position:relative}.dmi-money span{position:absolute;left:12px;top:12px;color:#475569}.dmi-money input{padding-left:26px!important}'
    + '.dmi-hint{font-size:.8rem;color:#64748B;margin:6px 0 0}'
    + '.dmi-styles{display:flex;gap:6px;margin:8px 0}'
    + '.dmi-style{border:1px solid #CBD5E1;background:#fff;border-radius:999px;padding:4px 12px;font:inherit;font-size:.8rem;cursor:pointer}'
    + '.dmi-style.on{background:#1E3A8A;color:#fff;border-color:#1E3A8A}'
    + '.dmi-prev{min-height:64px;border-bottom:1.5px solid #94A3B8;color:#1E3A8A;display:flex;align-items:flex-end;padding:0 4px 2px;overflow:hidden;white-space:nowrap}'
    + '.dmi-acts{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}'
    + '.dmi-cancel{height:40px;padding:0 16px;border-radius:10px;border:1px solid #CBD5E1;background:#fff;font:inherit;cursor:pointer}'
    + '.dmi-go{height:40px;padding:0 18px;border-radius:10px;border:none;background:#16A34A;color:#fff;font:inherit;font-weight:700;cursor:pointer}'
    + '.dmi-go[disabled]{opacity:.45;cursor:default}'
    + '.dmi-err{color:#B91C1C;font-size:.82rem;margin:8px 0 0}'
    + '.dmi-people button{display:block;width:100%;text-align:left;margin:0 0 8px;padding:10px 12px;border:1.5px solid #CBD5E1;border-radius:10px;background:#fff;font:inherit;cursor:pointer}'
    + '.dmi-people button.on{border-color:#1E3A8A;background:#EEF2FF}'
    + '.dmi-miss{margin:6px 0 0;padding-left:18px;font-size:.9rem}'
    + '.dmi-btns.off{opacity:.45;filter:grayscale(1);pointer-events:none}'
    + '.dmi-status{font-size:.82rem;font-weight:700;margin:0 0 6px}.dmi-status.ok{color:#15803D}.dmi-status.warn{color:#B45309}.dmi-status.bad{color:#B91C1C}'
    + '.dmi-aor-btn{margin:0 0 14px;height:40px;padding:0 18px;border-radius:10px;border:none;background:#B45309;color:#fff;font:inherit;font-weight:700;cursor:pointer}'
    + '.aor-row{display:grid;grid-template-columns:130px 1fr;border:1px solid #E2E8F0;border-radius:10px;margin:12px 0 16px;font-size:.9rem}'
    + '.aor-row div{padding:12px 14px}.aor-row div:first-child{color:#334155;font-weight:600;border-right:1px solid #E2E8F0}'
    + '.aor-q{font-weight:700;font-size:1rem;margin:0 0 12px}'
    + '.aor-acts{display:grid;grid-template-columns:1fr 1fr;gap:10px}'
    + '.aor-yes{height:44px;border:none;border-radius:10px;background:#16A34A;color:#fff;font:inherit;font-weight:700;cursor:pointer}'
    + '.aor-no{height:44px;border:1.5px solid #DC2626;border-radius:10px;background:#fff;color:#DC2626;font:inherit;font-weight:700;cursor:pointer}'
    + '.aor-yes[disabled],.aor-no[disabled]{opacity:.5;cursor:wait}';

  function css(){
    if (document.getElementById('dmi-css')) return;
    var s = document.createElement('style'); s.id = 'dmi-css'; s.textContent = CSS; document.head.appendChild(s);
  }
  // The script fonts must be LOADED before a canvas draws them, or the PNG gets a
  // plain fallback font: wait for the stylesheet, then for each face.
  var fontsReady = null;
  function loadFonts(){
    if (fontsReady) return fontsReady;
    fontsReady = new Promise(function(resolve){
      var l = document.createElement('link'); l.rel = 'stylesheet';
      l.href = 'https://fonts.googleapis.com/css2?family=Allura&family=Dancing+Script:wght@600&family=Great+Vibes&display=block';
      l.onload = l.onerror = function(){ resolve(); };
      document.head.appendChild(l);
    }).then(function(){
      if (!document.fonts || !document.fonts.load) return;
      return Promise.all(FONTS.map(function(f){ return document.fonts.load(f.size+'px '+f.css, 'Ag').catch(function(){}); }));
    });
    return fontsReady;
  }
  function fontLoaded(font){
    if (!document.fonts || !document.fonts.load) return Promise.resolve(true);
    var spec = font.size+'px '+font.css;
    return document.fonts.load(spec, 'Ag').then(function(list){ return list.length > 0 && document.fonts.check(spec, 'Ag'); },
                                                 function(){ return false; });
  }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function when(iso){
    try{ return new Date(iso).toLocaleString('en-US',{timeZone:'America/New_York',month:'short',day:'numeric',
      hour:'numeric',minute:'2-digit'})+' ET'; }catch(e){ return iso||''; }
  }
  function errText(err){
    var raw = (err && err.message) || '';
    try{ var d = JSON.parse(raw);
      if (d && d.missing) return { missing: d.missing };
      if (d && typeof d.detail === 'string') return { text: d.detail }; }catch(e){}
    return { text: raw || 'Something went wrong.' };
  }
  function api(){ return window.__ebAPI; }

  // ── modal helper ────────────────────────────────────────────────────────────
  function modal(html, wire, required){
    return new Promise(function(resolve){
      var ov = document.createElement('div'); ov.className = 'dmi-ov';
      ov.innerHTML = '<div class="dmi-m" role="dialog" aria-modal="true">'+html+'</div>';
      document.body.appendChild(ov);
      function done(v){ ov.remove(); resolve(v); }
      if (!required) ov.addEventListener('click', function(e){ if (e.target === ov) done(null); });
      var c = ov.querySelector('[data-x="cancel"]'); if (c) c.onclick = function(){ done(null); };
      wire(ov.querySelector('.dmi-m'), done);
      var f = ov.querySelector('input'); if (f) setTimeout(function(){ f.focus(); }, 30);
    });
  }

  // ── signature ───────────────────────────────────────────────────────────────
  function drawSignature(name, font){
    var c = document.createElement('canvas'), x = c.getContext('2d');
    var spec = font.size + 'px ' + font.css;
    x.font = spec;
    var w = Math.ceil(x.measureText(name).width) + 40;
    c.width = Math.max(120, Math.min(w, 1400)); c.height = Math.round(font.size * 1.6);
    x = c.getContext('2d'); x.font = spec; x.fillStyle = '#1E2A78'; x.textBaseline = 'alphabetic';
    x.fillText(name, 20, Math.round(font.size * 1.15));
    return c.toDataURL('image/png');   // transparent background
  }
  function signatureModal(defaultName, current){
    return loadFonts().then(function(){
      var style = (current && FONTS.filter(function(f){ return f.key===current.style; })[0]) || FONTS[0];
      var name = (current && current.typed_name) || defaultName || '';
      return modal(
        '<h3>'+(current ? 'Change your signature' : 'One-time signature')+'</h3>'
        + '<p class="for">'+(current ? 'Used on every DMI form you make.' : 'First DMI form only — saved to your profile, change it anytime.')+'</p>'
        + '<label>Type your full name to sign *</label><input type="text" data-sig="name" maxlength="80" value="'+esc(name)+'"/>'
        + '<div class="dmi-styles">'+FONTS.map(function(f){
            return '<button type="button" class="dmi-style" data-st="'+f.key+'">'+f.label+'</button>'; }).join('')+'</div>'
        + '<div class="dmi-prev" data-sig="prev"></div><p class="dmi-err" data-sig="err" hidden></p>'
        + '<div class="dmi-acts"><button type="button" class="dmi-cancel" data-x="cancel">Cancel</button>'
        + '<button type="button" class="dmi-go" data-sig="save">Save &amp; continue</button></div>',
        function(m, done){
          var inp = m.querySelector('[data-sig="name"]'), prev = m.querySelector('[data-sig="prev"]'),
              save = m.querySelector('[data-sig="save"]'), err = m.querySelector('[data-sig="err"]');
          function paint(){
            prev.style.fontFamily = style.css; prev.style.fontSize = Math.round(style.size*0.6)+'px';
            prev.textContent = inp.value.trim();
            save.disabled = !inp.value.trim();
            Array.prototype.forEach.call(m.querySelectorAll('[data-st]'), function(b){
              b.classList.toggle('on', b.getAttribute('data-st') === style.key); });
          }
          inp.addEventListener('input', paint);
          Array.prototype.forEach.call(m.querySelectorAll('[data-st]'), function(b){
            b.onclick = function(){ style = FONTS.filter(function(f){ return f.key===b.getAttribute('data-st'); })[0]; paint(); };
          });
          save.onclick = function(){
            var n = inp.value.trim(); if (!n) return;
            save.disabled = true; save.textContent = 'Saving…'; err.hidden = true;
            fontLoaded(style).then(function(ok){
              if (!ok) throw new Error(JSON.stringify({detail:'The signature font is still loading — check your connection and try again.'}));
              return api().post('/compliance/me/signature', { typed_name:n, style:style.key, png:drawSignature(n, style) });
            })
              .then(function(r){ done(r); })
              .catch(function(e){ save.disabled = false; save.textContent = 'Save & continue';
                err.textContent = errText(e).text || 'Could not save.'; err.hidden = false; });
          };
          paint();
        });
    });
  }
  function editSignature(){
    css();
    return api().get('/compliance/me/signature?_='+Date.now()).then(function(cur){
      return signatureModal('', cur && cur.saved ? cur : null);
    }).then(function(r){
      if (r && window.__ebShowToast) window.__ebShowToast('Signature saved', 'success');
      return r;
    });
  }

  // ── pop-ups ─────────────────────────────────────────────────────────────────
  function pickPerson(info){
    var sel = info.people[0].deal_id;
    return modal(
      '<h3>Which person?</h3><p class="for">This application has '+info.people.length+' people. The form is made for one of them.</p>'
      + '<div class="dmi-people">'+info.people.map(function(p){
          return '<button type="button" data-p="'+esc(p.deal_id)+'">'+esc(p.name)+(p.primary?' <small style="color:#64748B">· primary applicant</small>':'')+'</button>';
        }).join('')+'</div>'
      + '<div class="dmi-acts"><button type="button" class="dmi-cancel" data-x="cancel">Cancel</button>'
      + '<button type="button" class="dmi-go" data-p-go>Continue</button></div>',
      function(m, done){
        function paint(){ Array.prototype.forEach.call(m.querySelectorAll('[data-p]'), function(b){
          b.classList.toggle('on', b.getAttribute('data-p') === sel); }); }
        Array.prototype.forEach.call(m.querySelectorAll('[data-p]'), function(b){
          b.onclick = function(){ sel = b.getAttribute('data-p'); paint(); }; });
        m.querySelector('[data-p-go]').onclick = function(){
          done(info.people.filter(function(p){ return p.deal_id === sel; })[0]); };
        paint();
      });
  }
  function missingModal(form, person, labels, info){
    var sigOther = labels.indexOf('Agent signature') !== -1 && !info.owner_is_me;
    return modal(
      '<h3>'+esc(form.title)+' — can’t make it yet</h3><p class="for">For: <b>'+esc(person.name)+'</b>. This is missing:</p>'
      + '<ul class="dmi-miss">'+labels.map(function(l){ return '<li>'+esc(l)+'</li>'; }).join('')+'</ul>'
      + '<p class="dmi-hint">'+(sigOther ? esc(info.owner_name||'The agent')+' hasn’t saved a signature yet — it’s set on their first DMI form. ' : '')
      + 'An admin can fix the deal in All Deals (Edit); the agent NPN is in Settings → Licenses &amp; Appointments.</p>'
      + '<div class="dmi-acts"><button type="button" class="dmi-go" data-x="cancel">OK</button></div>',
      function(){});
  }
  function askModal(form, person, ask){
    var needIncome = form.asks_income, needSsn = ask.indexOf('ssn_last4') !== -1, needDob = ask.indexOf('dob') !== -1;
    if (!needIncome && !needSsn && !needDob) return Promise.resolve({});
    var inc = person.income ? Number(person.income).toLocaleString('en-US') : '';
    return modal(
      '<h3>'+esc(form.title)+'</h3><p class="for">For: <b>'+esc(person.name)+'</b>'+(person.ffm_id?' · FFM ID '+esc(person.ffm_id):'')+'</p>'
      + (needIncome ? '<label>Annual household income *</label><div class="dmi-money"><span>$</span>'
          + '<input type="text" inputmode="numeric" data-a="income" value="'+esc(inc)+'" placeholder="17,000"/></div>'
          + '<p class="dmi-hint">Use the amount reported on the Marketplace application.</p>' : '')
      + (needSsn ? '<label>SSN — last 4 digits *</label><input type="text" inputmode="numeric" maxlength="4" data-a="ssn" placeholder="1234"/>'
          + '<p class="dmi-hint">Only the last 4 ever go on the form.</p>' : '')
      + (needDob ? '<label>Date of birth *</label><input type="text" inputmode="numeric" maxlength="10" data-a="dob" placeholder="MM/DD/YYYY"/>' : '')
      + '<p class="dmi-err" data-a="err" hidden></p>'
      + '<div class="dmi-acts"><button type="button" class="dmi-cancel" data-x="cancel">Cancel</button>'
      + '<button type="button" class="dmi-go" data-a="go">Create PDF ⬇</button></div>',
      function(m, done){
        var go = m.querySelector('[data-a="go"]'), err = m.querySelector('[data-a="err"]');
        var fi = m.querySelector('[data-a="income"]'), fs = m.querySelector('[data-a="ssn"]'), fd = m.querySelector('[data-a="dob"]');
        function digits(el){ return el ? el.value.replace(/\D/g,'') : ''; }
        function ok(){
          return (!fi || Number(digits(fi)) > 0) && (!fs || /^\d{4}$/.test(fs.value))
            && (!fd || /^\d{2}\/\d{2}\/\d{4}$/.test(fd.value));
        }
        function paint(){ go.disabled = !ok(); }
        if (fi) fi.addEventListener('input', function(){
          var n = digits(fi); fi.value = n ? Number(n).toLocaleString('en-US') : ''; paint(); });
        if (fs) fs.addEventListener('input', function(){ fs.value = digits(fs).slice(0,4); paint(); });
        if (fd) fd.addEventListener('input', function(){
          var d = digits(fd).slice(0,8);
          fd.value = d.length > 4 ? d.slice(0,2)+'/'+d.slice(2,4)+'/'+d.slice(4) : d.length > 2 ? d.slice(0,2)+'/'+d.slice(2) : d;
          paint(); });
        go.onclick = function(){
          if (!ok()) return;
          var body = {};
          if (fi) body.income = digits(fi);
          if (fs) body.ssn_last4 = fs.value;
          if (fd) body.dob = fd.value;
          go.disabled = true; go.textContent = 'Creating…'; err.hidden = true;
          done({ body: body });
        };
        m.addEventListener('keydown', function(e){ if (e.key === 'Enter' && ok()) go.click(); });
        paint();
      });
  }

  // ── download (token in the URL: Content-Disposition does the save, iPad too) ──
  function tokenFresh(){
    try{ var t = localStorage.getItem('access_token') || '';
      var p = JSON.parse(atob(t.split('.')[1].replace(/-/g,'+').replace(/_/g,'/')));
      return !p.exp || p.exp*1000 > Date.now() + 60000; }catch(e){ return true; }
  }
  function download(path){
    var go = function(){
      var base = (api() && api().baseUrl) || '';
      var a = document.createElement('a');
      a.href = base + '/api/v1' + path + '?token=' + encodeURIComponent(localStorage.getItem('access_token') || '');
      a.rel = 'noopener'; document.body.appendChild(a); a.click(); a.remove();
    };
    if (tokenFresh()) return go();
    Promise.resolve(api().get('/auth/me')).catch(function(){}).then(go);
  }

  // ── AOR check (CM + AOR spec): required, no X / Cancel ─────────────────────
  function aorModal(aor){
    var notOnCm = aor.basis === 'not_on_cm';
    var html = notOnCm
      ? '<h3>Carrier not on your carrier mix</h3>'
        + '<p class="aor-q" style="font-weight:600;margin-top:10px">'+esc(aor.text)+'</p>'
        + '<p class="dmi-err" data-aor="err" hidden></p>'
        + '<div class="dmi-acts"><button type="button" class="dmi-go" data-aor="okay">Okay</button></div>'
      : '<h3>Check your agent of record</h3>'
        + '<p class="for">Open this client in HealthSherpa → Exchange data → <b>Agent of record</b>.</p>'
        + '<div class="aor-row"><div>Agent of record</div><div>'+esc(aor.text)+'</div></div>'
        + '<p class="aor-q">Does your HealthSherpa account show this AOR?</p>'
        + '<div class="aor-acts"><button type="button" class="aor-yes" data-aor="yes">Yes, it matches</button>'
        + '<button type="button" class="aor-no" data-aor="no">No</button></div>'
        + '<p class="dmi-err" data-aor="err" hidden></p>';
    return modal(html, function(m, done){
      var err = m.querySelector('[data-aor="err"]');
      Array.prototype.forEach.call(m.querySelectorAll('[data-aor="yes"],[data-aor="no"],[data-aor="okay"]'), function(b){
        b.onclick = function(){
          var ans = b.getAttribute('data-aor');
          Array.prototype.forEach.call(m.querySelectorAll('button'), function(x){ x.disabled = true; });
          err.hidden = true;
          api().post('/compliance/deals/'+encodeURIComponent(aor.deal_id)+'/aor', { answer: ans })
            .then(function(r){
              if (ans !== 'no') return done(r);
              m.innerHTML = '<h3>Thanks — noted</h3><p class="for" style="font-size:.95rem;color:#0F172A">Your sale is logged. An admin has been notified to help fix the AOR.</p>'
                + '<div class="dmi-acts"><button type="button" class="dmi-go" data-aor="close">OK</button></div>';
              m.querySelector('[data-aor="close"]').onclick = function(){ done(r); };
            })
            .catch(function(e){
              Array.prototype.forEach.call(m.querySelectorAll('button'), function(x){ x.disabled = false; });
              err.textContent = errText(e).text || 'Could not save. Try again.'; err.hidden = false;
            });
        };
      });
    }, true);
  }

  // ── the card ────────────────────────────────────────────────────────────────
  function mount(el, opts){
    opts = opts || {}; css();
    var info = null, busy = null;

    function render(){
      var forms = (info && info.forms) || [
        {key:'income', title:'Income Verification', asks_income:true},
        {key:'loss_of_coverage', title:'Loss of Coverage'}, {key:'medicare_medicaid', title:'Medicare & Medicaid'}];
      var aor = info && info.aor, aorLock = !!(info && info.locked);
      var status = '';
      if (aor && aor.needed && aor.answered){
        status = aor.status === 'confirmed' ? '<p class="dmi-status ok">✓ Sale logged · AOR confirmed</p>'
          : aor.status === 'review' ? '<p class="dmi-status bad">Sale logged · AOR sent to an admin for review</p>'
          : '<p class="dmi-status warn">Sale logged · carrier not on the carrier mix (admin to confirm)</p>';
      } else if (opts.dealId && !opts.locked && info && !aorLock) status = '<p class="dmi-status ok">✓ Sale logged</p>';
      var h = '<div class="dmi-card'+(opts.locked||!opts.dealId?' locked':'')+'"><span class="dmi-new">NEW</span>'
        + status
        + '<div class="dmi-eyebrow">— Only if the Marketplace asks for documents</div>'
        + '<div class="dmi-title">DMI forms</div>'
        + '<p class="dmi-sub">'+(opts.locked||!opts.dealId ? 'No DMI options yet — they unlock once the sale is logged.'
            : aorLock ? 'Answer the agent-of-record check first — then these unlock.'
            : 'If the Marketplace asks for documents, click a form. It fills itself in and downloads as a PDF. Otherwise, you\'re done.')+'</p>'
        + (aorLock ? '<button type="button" class="dmi-aor-btn" data-dmi-aor>Check agent of record</button>' : '')
        + '<div class="dmi-btns'+(aorLock?' off':'')+'">'+forms.map(function(f){
            return '<button type="button" class="dmi-btn" data-dmi="'+f.key+'"'+(busy===f.key?' disabled':'')+'>⬇ '+esc(f.title)
              + '<small>'+(busy===f.key ? 'Working…' : (f.asks_income ? 'asks for income' : 'instant'))+'</small></button>';
          }).join('')+'</div>';
      if (info){
        h += '<div class="dmi-foot"><span>Signed by '+esc(info.owner_name||'the agent')+(info.owner_has_signature?'':' (signature not saved yet)')+'</span>'
          + (info.owner_is_me ? '<button type="button" class="dmi-link" data-dmi-sig>✎ Change my signature</button>' : '')+'</div>';
        if (info.history && info.history.length) h += '<ul class="dmi-hist">'+info.history.slice(0,6).map(function(x){
          return '<li>⬇ '+esc(x.title)+' · '+esc(x.person)+' · by '+esc(x.by)+' · '+esc(when(x.at))+'</li>'; }).join('')+'</ul>';
      }
      el.innerHTML = h + '</div>';
    }
    function load(){
      if (!opts.dealId || opts.locked) return Promise.resolve(render());
      return api().get('/compliance/deals/'+encodeURIComponent(opts.dealId)+'/dmi?_='+Date.now())
        .then(function(r){
          info = r; render();
          if (opts.autoAor && info.locked && info.aor && info.aor.needed){ opts.autoAor = false; askAor(); }
        }).catch(function(){ render(); });
    }
    var asking = false;
    function askAor(){
      if (asking || !info || !info.aor || !info.aor.needed) return;
      asking = true;
      aorModal(info.aor).then(function(){ asking = false; return load(); });
    }

    function run(key){
      var form = info.forms.filter(function(f){ return f.key === key; })[0];
      var chosen;
      busy = key; render();
      var step = info.people.length > 1 ? pickPerson(info) : Promise.resolve(info.people[0]);
      step.then(function(person){
        if (!person) return null;
        chosen = person.deal_id;
        // First DMI of the deal's own agent: save the signature, then carry on.
        if (info.owner_is_me && !info.owner_has_signature){
          return signatureModal(info.owner_name, null).then(function(sig){
            if (!sig) return null;
            return load().then(function(){ return info.people.filter(function(p){ return p.deal_id === chosen; })[0]; });
          });
        }
        return person;
      }).then(function(person){
        if (!person) return null;
        var need = person.forms[key];
        if (need.blocked.length) return missingModal(form, person, need.blocked, info).then(function(){ return null; });
        return askModal(form, person, need.ask).then(function(a){
          if (!a) return null;
          return api().post('/compliance/deals/'+encodeURIComponent(person.deal_id)+'/dmi/'+key+'/prepare', a.body || {})
            .then(function(r){ download(r.download); return true; })
            .catch(function(e){
              var x = errText(e);
              if (x.missing) return missingModal(form, person, x.missing, info);
              if (window.__ebShowToast) window.__ebShowToast(x.text, 'error'); else alert(x.text);
            });
        });
      }).then(function(){ busy = null; setTimeout(load, 1500); render(); },
              function(){ busy = null; render(); });
    }

    el.addEventListener('click', function(e){
      if (e.target.closest('[data-dmi-sig]')){ editSignature().then(load); return; }
      if (e.target.closest('[data-dmi-aor]')){ askAor(); return; }
      var b = e.target.closest('[data-dmi]'); if (!b || !info || busy || info.locked) return;
      run(b.getAttribute('data-dmi'));
    });
    load();
    return { reload: load, setDeal: function(id, o){ opts.dealId = id; opts.locked = false;
      opts.autoAor = !!(o && o.autoAor); return load(); } };
  }

  window.DMI = { mount: mount, editSignature: editSignature };
})();
