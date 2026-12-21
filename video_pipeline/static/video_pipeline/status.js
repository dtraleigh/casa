/* Casa video pipeline: the status page. While the job waits or publishes, the
 * steps are refreshed from status.json every 2 s. When the job finishes or
 * stops, the page reloads to show the result and its buttons. */
(function () {
    'use strict';

    var panel = document.getElementById('vp-steps');
    if (!panel || panel.dataset.watching !== '1') return;

    var POLL_MS = 2000;
    var RETRY_MS = 10000;
    var url = panel.dataset.statusUrl;
    var state = panel.dataset.state;
    var icons = {};
    document.querySelectorAll('#vp-step-icons [data-icon]').forEach(function (icon) {
        icons[icon.dataset.icon] = icon.innerHTML;
    });

    function render(steps) {
        steps.forEach(function (step) {
            var row = panel.querySelector('[data-vp-step-row="' + step.key + '"]');
            if (!row) return;
            if (row.dataset.state !== step.state) {
                row.dataset.state = step.state;
                row.querySelector('[data-vp-step-icon]').innerHTML = icons[step.state] || icons.pending;
                row.querySelector('[data-vp-step-state]').textContent = '(' + step.state + ')';
            }
            row.querySelector('[data-vp-step-detail]').textContent = step.detail || '';
        });
    }

    function poll() {
        fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
            .then(function (response) {
                if (response.status === 403 || response.status === 404) return { state: 'gone' };
                if (!response.ok) throw new Error(response.status);
                return response.json();
            })
            .then(function (status) {
                if (status.state !== state) {
                    window.location.reload();
                    return;
                }
                render(status.publish.steps);
                var warning = document.getElementById('vp-worker-warning');
                if (warning) warning.hidden = status.worker.running;
                window.setTimeout(poll, POLL_MS);
            }, function () {
                window.setTimeout(poll, RETRY_MS);
            });
    }

    window.setTimeout(poll, POLL_MS);
})();
