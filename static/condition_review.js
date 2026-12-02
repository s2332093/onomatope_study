// Revisit the knowledge table after an incorrect prerequisite judgment.
(() => {
  const dialog = document.getElementById('conditionReview');
  if (!dialog) return;
  const title = document.getElementById('conditionReviewTitle');
  const prompt = document.getElementById('conditionReviewPrompt');
  const seconds = document.getElementById('conditionReviewSeconds');
  const duration = 10000;
  let current = null;
  let timer = null;

  function remaining() {
    return Math.max(0, current.remaining - (current.activeSince === null ? 0 : performance.now() - current.activeSince));
  }

  function finish(reason, restoreFocus = true) {
    if (!current) return;
    const review = current;
    const activeMs = duration - remaining();
    current = null;
    clearTimeout(timer);
    timer = null;
    dialog.close();
    window.studyEvent?.('condition_review_close', {
      expression:review.key, features:review.features,
      review_active_ms:Math.round(activeMs), reason, review_version:'2026-12-02-10s',
    });
    if (restoreFocus && review.focusTarget?.isConnected) review.focusTarget.focus({preventScroll:true});
  }

  function tick() {
    clearTimeout(timer);
    const left = remaining();
    seconds.textContent = Math.ceil(left / 1000);
    if (left <= 0) finish('timeout');
    else if (!document.hidden) timer = setTimeout(tick, Math.min(250, left));
  }

  window.studyConditionReview = ({key, label, features, focusTarget}) => {
    // If two checks return together, restart ten seconds for the latest error.
    finish('replaced', false);
    current = {key, features, focusTarget, remaining:duration,
      activeSince:document.hidden ? null : performance.now()};
    prompt.textContent = `「〜${label}」の${features.join('・')}を確認してください．色の付いた行が，今判定した文法形式です．`;
    let targetRow;
    dialog.querySelectorAll('[data-expression-key]').forEach(row => {
      const target = row.dataset.expressionKey === key;
      row.classList.toggle('is-review-target', target);
      if (target) targetRow = row;
    });
    seconds.textContent = '10';
    dialog.showModal();
    title.focus();
    targetRow?.scrollIntoView({block:'nearest'});
    window.studyEvent?.('condition_review_open', {
      expression:key, features, duration_ms:duration, review_version:'2026-12-02-10s',
    });
    tick();
  };

  // Keep the table separate from the answer form for the full viewing period.
  dialog.addEventListener('cancel', event => event.preventDefault());
  document.addEventListener('visibilitychange', () => {
    if (!current) return;
    current.remaining = remaining();
    current.activeSince = document.hidden ? null : performance.now();
    tick();
  });
  window.addEventListener('pagehide', () => finish('page_leave', false));
})();
