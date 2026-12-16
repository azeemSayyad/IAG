/* Effective date widget — Add Deal, My Deals, All Deals (owner's spec, 2026-12-16).
 *
 *   EffDate.mount(el)                    Add Deal: auto date for a sale logged today;
 *                                        an edit is kept on the page and sent with Log Sale.
 *   EffDate.mount(el, {dealId: id})      a saved deal: Edit saves at once
 *                                        (PATCH /compliance/deals/{id}/effective-date).
 *
 * Read-only box + Edit. Edit offers the 1st of each of the next 3 months (auto date
 * preselected); admins also get "any 1st". The server holds the rules
 * (app/compliance/effective_date.py) — this file only shows what it sends.
 * mount() returns {value(), edited()} — value() is YYYY-MM-DD or null.
 */
(function(){
  'use strict';
  if (window.EffDate) return;

  var CSS = ''
    + '.ed-card{border:1px solid #E2E8F0;border-radius:12px;padding:14px 16px;background:#fff;color:#0F172A}'
    + '.ed-label{font-size:.72rem;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:#475569;margin-bottom:8px}'
    + '.ed-tag{display:inline-block;margin-left:4px;padding:1px 8px;border-radius:999px;font-size:.66rem;letter-spacing:.06em}'
    + '.ed-tag.auto{background:#DCFCE7;color:#15803D}.ed-tag.backfilled{background:#E2E8F0;color:#334155}'
    + '.ed-tag.edited{background:#FEF3C7;color:#92400E}'
    + '.ed-row{display:flex;gap:10px;align-items:center}'
    + '.ed-val{flex:1;min-width:0;height:42px;box-sizing:border-box;padding:0 12px;border:1px solid #CBD5E1;border-radius:10px;background:#F1F5F9;color:#0F172A;font:inherit;font-size:1rem}'
    + '.ed-btn{height:42px;padding:0 16px;border-radius:10px;border:1.5px solid #1E3A8A;background:#fff;color:#1E3A8A;font:inherit;font-weight:700;cursor:pointer;white-space:nowrap}'
    + '.ed-btn[disabled]{opacity:.5;cursor:default}'
    + '.ed-hint{margin:8px 0 0;font-size:.8rem;color:#64748B}'
    + '.ed-pick{margin-top:12px;border:1.5px solid #1E3A8A;border-radius:12px;padding:12px 14px}'
    + '.ed-chips{display:flex;flex-wrap:wrap;gap:8px;margin:4px 0 10px}'
    + '.ed-chip{height:36px;padding:0 14px;border-radius:999px;border:none;background:#EEF2F7;color:#0F172A;font:inherit;font-weight:600;cursor:pointer}'
    + '.ed-chip.on{background:#1E3A8A;color:#fff}'
    + '.ed-any{display:flex;align-items:center;gap:8px;font-size:.8rem;color:#475569;margin-bottom:10px}'
    + '.ed-any input{height:34px;border:1px solid #CBD5E1;border-radius:8px;padding:0 8px;font:inherit}'
    + '.ed-acts{display:flex;justify-content:flex-end;gap:8px}'
    + '.ed-cancel{height:38px;padding:0 16px;border-radius:10px;border:1px solid #CBD5E1;background:#fff;font:inherit;cursor:pointer;color:#0F172A}'
    + '.ed-save{height:38px;padding:0 18px;border-radius:10px;border:none;background:#16A34A;color:#fff;font:inherit;font-weight:700;cursor:pointer}'
    + '.ed-save[disabled]{opacity:.5;cursor:default}'
    + '.ed-err{color:#B91C1C;font-size:.8rem;margin:6px 0 0}'
    + '.ed-hist{margin:10px 0 0;padding:0;list-style:none;font-size:.78rem;color:#64748B}'
    + '.ed-hist li{padding:2px 0}';

  function css(){
    if (document.getElementById('ed-css')) return;
    var s = document.createElement('style'); s.id = 'ed-css'; s.textContent = CSS;
    document.head.appendChild(s);
  }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function us(iso){ if(!iso) return ''; var p = String(iso).slice(0,10).split('-'); return p[1]+'/'+p[2]+'/'+p[0]; }
  function when(iso){
    try{ return new Date(iso).toLocaleString('en-US',{timeZone:'America/New_York',month:'short',day:'numeric',
      year:'numeric',hour:'numeric',minute:'2-digit'})+' ET'; }catch(e){ return iso||''; }
  }
  function errText(err){
    var raw = (err && err.message) || '';
    try{ var d = JSON.parse(raw); if (d && typeof d.detail === 'string') return d.detail; }catch(e){}
    return raw || 'Could not save the effective date.';
  }
  var TAGS = { auto:['AUTO','auto'], backfilled:['AUTO (BACKFILLED)','backfilled'], edited:['EDITED','edited'] };

  function mount(el, opts){
    opts = opts || {};
    css();
    var st = null, open = false, pick = null, busy = false, error = '';
    var api = window.__ebAPI;

    function load(){
      var path = opts.dealId ? '/compliance/deals/'+encodeURIComponent(opts.dealId)+'/effective-date'
                             : '/compliance/deals/effective-date/options';
      el.innerHTML = '<div class="ed-card"><div class="ed-label">Effective date</div><div class="ed-hint">Loading…</div></div>';
      return api.get(path + (opts.dealId ? '?_='+Date.now() : '')).then(function(r){
        st = r;
        if (!opts.dealId){ st.effective_date = r.selected; st.effective_date_source = 'auto'; }
        render();
      }).catch(function(){
        el.innerHTML = '<div class="ed-card"><div class="ed-label">Effective date</div>'
          + '<div class="ed-hint">'+(opts.dealId ? 'Could not load the effective date.'
             : 'Set automatically from today’s date when the sale is logged.')+'</div></div>';
      });
    }

    function render(){
      var t = TAGS[st.effective_date_source] || (st.effective_date ? TAGS.auto : null);
      var h = '<div class="ed-card">'
        + '<div class="ed-label">Effective date'+(t?' · <span class="ed-tag '+t[1]+'">'+t[0]+'</span>':'')+'</div>'
        + '<div class="ed-row"><input class="ed-val" readonly tabindex="-1" aria-label="Effective date" value="'+esc(us(st.effective_date)||'—')+'"/>'
        + '<button class="ed-btn" type="button" data-ed="edit"'+(open?' disabled':'')+'>✎ Edit</button></div>'
        + '<p class="ed-hint">Set from the date this sale was logged. Tap Edit only if the plan starts on a different date.'
        + (st.effective_date ? ' Coverage year '+esc(String(st.effective_date).slice(0,4))+'.' : '')
        + (st.household > 1 ? ' Applies to all '+st.household+' people on this application.' : '')+'</p>';
      if (open){
        var any = st.can_pick_any;
        h += '<div class="ed-pick"><div class="ed-label">Pick the plan start date</div><div class="ed-chips">'
          + st.choices.map(function(c){
              return '<button type="button" class="ed-chip'+(c===pick?' on':'')+'" data-ed-c="'+esc(c)+'">'+esc(us(c))+(c===pick?' ✓':'')+'</button>';
            }).join('') + '</div>'
          + (any ? '<label class="ed-any">Admin — any 1st of a month: <input type="month" data-ed="any" value="'
                 + esc(st.choices.indexOf(pick)===-1 && pick ? pick.slice(0,7) : '')+'"/></label>' : '')
          + '<div class="ed-acts"><button type="button" class="ed-cancel" data-ed="cancel">Cancel</button>'
          + '<button type="button" class="ed-save" data-ed="save"'+(busy||!pick?' disabled':'')+'>'+(busy?'Saving…':'Save')+'</button></div>'
          + (error ? '<p class="ed-err">'+esc(error)+'</p>' : '')
          + '<p class="ed-hint">The logged date’s auto date is preselected. Once saved, the field shows an EDITED tag.</p></div>';
      }
      if (st.history && st.history.length){
        h += '<ul class="ed-hist">' + st.history.map(function(x){
          return '<li>Changed '+esc(us(x.old_date)||'—')+' → '+esc(us(x.new_date))+' by '+esc(x.changed_by)+' · '+esc(when(x.changed_at))+'</li>';
        }).join('') + '</ul>';
      }
      el.innerHTML = h + '</div>';
    }

    el.addEventListener('click', function(e){
      var b = e.target.closest('[data-ed],[data-ed-c]'); if (!b || !st) return;
      var c = b.getAttribute('data-ed-c'), a = b.getAttribute('data-ed');
      if (c){ pick = c; error = ''; render(); return; }
      if (a === 'edit'){ open = true; pick = st.effective_date || st.auto; error = ''; render(); }
      else if (a === 'cancel'){ open = false; error = ''; render(); }
      else if (a === 'save') save();
    });
    el.addEventListener('change', function(e){
      if (e.target.getAttribute('data-ed') !== 'any' || !e.target.value) return;
      pick = e.target.value + '-01'; error = ''; render();
    });

    function save(){
      if (!pick) return;
      if (!opts.dealId){        // Add Deal: kept here, sent with Log Sale
        st.effective_date = pick;
        st.effective_date_source = (pick === st.auto) ? 'auto' : 'edited';
        open = false; render();
        if (opts.onChange) opts.onChange(pick);
        return;
      }
      busy = true; error = ''; render();
      api.patch('/compliance/deals/'+encodeURIComponent(opts.dealId)+'/effective-date', {effective_date: pick})
        .then(function(r){
          st = r; busy = false; open = false; render();
          if (window.__ebShowToast) window.__ebShowToast('Effective date saved', 'success');
          if (opts.onChange) opts.onChange(r.effective_date, r);
        })
        .catch(function(err){ busy = false; error = errText(err); render(); });
    }

    load();
    return {
      value: function(){ return st ? st.effective_date : null; },
      edited: function(){ return !!st && st.effective_date_source === 'edited'; }
    };
  }

  window.EffDate = { mount: mount };
})();
