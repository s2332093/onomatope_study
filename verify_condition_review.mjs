// Unit-level DOM adapter: review timing and focus without controlling a browser.
import vm from 'node:vm';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const source = fs.readFileSync(new URL('static/condition_review.js', import.meta.url), 'utf8');

function environment() {
  let now = 0, nextTimer = 0;
  const timers = new Map(), handlers = {}, events = [];
  const focusTarget = {isConnected:true, focused:0, focus(){this.focused++;}};
  const rows = ['shihajimeru','shidasu'].map(key => ({
    dataset:{expressionKey:key}, highlighted:false, scrolled:0,
    classList:{toggle(name, active){rows.find(r => r.dataset.expressionKey === key).highlighted = active;}},
    scrollIntoView(){this.scrolled++;},
  }));
  const dialog = {open:false, opened:0, closed:0, handlers:{},
    showModal(){this.open = true;this.opened++;},close(){this.open = false;this.closed++;},
    addEventListener(name, callback){this.handlers[name] = callback;},
    querySelectorAll(){return rows;},
  };
  const title = {focused:0, focus(){this.focused++;}}, prompt = {}, seconds = {};
  const nodes = {conditionReview:dialog,conditionReviewTitle:title,
    conditionReviewPrompt:prompt,conditionReviewSeconds:seconds};
  const doc = {hidden:false,getElementById:id=>nodes[id],
    addEventListener(name, callback){handlers[name] = callback;}};
  const ctx = {document:doc,performance:{now:()=>now},
    setTimeout(callback, delay){const id=++nextTimer;timers.set(id,{callback,at:now+delay});return id;},
    clearTimeout:id=>timers.delete(id),
    addEventListener(name, callback){handlers[name] = callback;},
    studyEvent:(event, detail)=>events.push({event,detail}),
  };
  ctx.window = ctx;
  vm.runInNewContext(source, ctx);
  return {dialog,rows,title,prompt,seconds,doc,events,focusTarget,
    show(key='shihajimeru', target=focusTarget){ctx.studyConditionReview({key,label:key,features:['動作性'],focusTarget:target});},
    advance(ms){
      const end = now + ms;
      while (true) {
        const next = [...timers.entries()].filter(([,t])=>t.at<=end).sort((a,b)=>a[1].at-b[1].at)[0];
        if (!next) break;
        now=next[1].at;timers.delete(next[0]);next[1].callback();
      }
      now=end;
    },
    visibility(hidden){doc.hidden=hidden;handlers.visibilitychange();},
    leave(){handlers.pagehide();},
  };
}

// Exactly ten visible seconds; keyboard dismissal cannot reveal answers early.
{
  const e = environment();e.show();
  assert.equal(e.dialog.open, true);assert.equal(e.title.focused, 1);
  assert.equal(String(e.seconds.textContent), '10');
  assert.equal(e.rows[0].highlighted, true);assert.equal(e.rows[1].highlighted, false);
  assert.match(e.prompt.textContent, /動作性/);
  let prevented = false;e.dialog.handlers.cancel({preventDefault(){prevented=true;}});
  assert.equal(prevented, true);assert.equal(e.dialog.open, true);
  e.advance(9999);assert.equal(e.dialog.open, true);assert.equal(String(e.seconds.textContent), '1');
  e.advance(1);assert.equal(e.dialog.open, false);assert.equal(e.focusTarget.focused, 1);
  assert.equal(e.events.at(-1).detail.review_active_ms, 10000);
  assert.equal(e.events.at(-1).detail.reason, 'timeout');
  e.advance(10000);assert.equal(e.dialog.closed, 1);
}

// Switching tabs does not consume the learner's ten seconds of viewing time.
{
  const e = environment();e.show();e.advance(3000);e.visibility(true);e.advance(60000);
  assert.equal(e.dialog.open, true);assert.equal(String(e.seconds.textContent), '7');
  e.visibility(false);e.advance(6999);assert.equal(e.dialog.open, true);
  e.advance(1);assert.equal(e.dialog.open, false);
  assert.equal(e.events.at(-1).detail.review_active_ms, 10000);
}

// A second in-flight error gets its own ten seconds and restores the latest field.
{
  const e = environment();e.show();e.advance(4000);
  const target = {isConnected:true,focused:0,focus(){this.focused++;}};
  e.show('shidasu',target);
  assert.equal(e.rows[0].highlighted,false);assert.equal(e.rows[1].highlighted,true);
  assert.equal(e.events[1].detail.reason,'replaced');
  assert.equal(e.events[1].detail.review_active_ms,4000);
  e.advance(9999);assert.equal(e.dialog.open,true);
  e.advance(1);assert.equal(e.dialog.open,false);
  assert.equal(target.focused,1);assert.equal(e.focusTarget.focused,0);
}

// Leaving the page records partial viewing time and cancels the timer.
{
  const e = environment();e.show();e.advance(1250);e.leave();
  assert.equal(e.events.at(-1).detail.reason,'page_leave');
  assert.equal(e.events.at(-1).detail.review_active_ms,1250);
  assert.equal(e.focusTarget.focused,0);e.advance(20000);assert.equal(e.dialog.closed,1);
}
console.log('OK: ten-second review, hidden-tab pause, dismissal prevention, repeated errors and focus restoration');
