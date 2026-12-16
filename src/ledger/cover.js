/* Cover Story controller — window.LedgerCover
 * complete({ onReveal }) -> Promise<boolean>
 * fail({ onRetry })       -> boolean
 * onRetry(handler)        -> void
 */
;(function () {
  'use strict';

  var root = document.getElementById('ledger-cover');

  if (!root) {
    window.LedgerCover = Object.freeze({
      complete: function () { return Promise.resolve(false); },
      fail: function () { return false; },
      onRetry: function () {}
    });
    return;
  }

  var loadingNodes = root.querySelectorAll('[data-lc-loading]');
  var errorNodes = root.querySelectorAll('[data-lc-error]');
  var retryButton = root.querySelector('[data-lc-retry]');
  var announcer = root.querySelector('[data-lc-announcer]');
  var reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

  var state = 'loading';
  var retryHandler = function () { window.location.reload(); };
  var exitPromise = null;
  var exitResolve = null;
  var exitTimer = null;

  function clearExitTimer() {
    if (exitTimer !== null) {
      window.clearTimeout(exitTimer);
      exitTimer = null;
    }
    root.removeEventListener('animationend', onExitAnimationEnd);
  }

  function finish() {
    if (state !== 'leaving') return;
    state = 'hidden';
    clearExitTimer();
    root.hidden = true;
    root.dataset.state = 'hidden';
    if (exitResolve) {
      var resolve = exitResolve;
      exitResolve = null;
      resolve(true);
    }
  }

  function onExitAnimationEnd(event) {
    if (event.target === root && event.animationName === 'lc-cover-exit') finish();
  }

  function complete(options) {
    if (exitPromise) return exitPromise;
    if (state !== 'loading') return Promise.resolve(false);

    var opts = options || {};
    if (opts.onReveal !== undefined && typeof opts.onReveal !== 'function') {
      return Promise.reject(new TypeError('LedgerCover.complete: onReveal must be a function'));
    }

    // Reveal the report underneath before the cover starts leaving.
    if (opts.onReveal) {
      try {
        opts.onReveal();
      } catch (error) {
        fail();
        return Promise.resolve(false);
      }
    }

    state = 'leaving';
    root.dataset.state = 'leaving';
    root.setAttribute('aria-busy', 'false');
    root.setAttribute('aria-hidden', 'true');
    if (announcer) announcer.textContent = '';

    if (reducedMotion.matches) {
      finish();
      return Promise.resolve(true);
    }

    exitPromise = new Promise(function (resolve) {
      exitResolve = resolve;
      root.addEventListener('animationend', onExitAnimationEnd);
      // The exit sequence is 900ms. The timer also covers cancelled or
      // suppressed animations, background tabs, and missing events.
      exitTimer = window.setTimeout(finish, 1020);
    });
    return exitPromise;
  }

  function fail(options) {
    if (state === 'error') return true;
    if (state !== 'loading') return false;

    var opts = options || {};
    if (typeof opts.onRetry === 'function') retryHandler = opts.onRetry;

    state = 'error';
    root.dataset.state = 'error';
    root.setAttribute('aria-busy', 'false');

    loadingNodes.forEach(function (node) { node.hidden = true; });
    errorNodes.forEach(function (node) { node.hidden = false; });

    if (announcer) {
      announcer.setAttribute('aria-live', 'assertive');
      announcer.textContent = 'The report could not load. Try again to reopen your ledger.';
    }
    if (retryButton && typeof retryButton.focus === 'function') {
      retryButton.focus({ preventScroll: true });
    }
    return true;
  }

  function onRetry(handler) {
    if (typeof handler !== 'function') {
      throw new TypeError('LedgerCover.onRetry: handler must be a function');
    }
    retryHandler = handler;
  }

  if (retryButton) {
    retryButton.addEventListener('click', function (event) {
      if (state === 'error') retryHandler.call(retryButton, event);
    });
  }

  window.LedgerCover = Object.freeze({
    complete: complete,
    fail: fail,
    onRetry: onRetry
  });
})();