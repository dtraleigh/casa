/* Casa video pipeline: the poster page.
 *
 * Frames are JPEGs made by the server from the original (frame_view), since
 * the browser often can't play the original. While the slider is dragged,
 * the nearest filmstrip thumbnail stands in; when it's let go, or after a
 * step button or a thumbnail, the exact frame loads at 960 px. Every time is
 * snapped to a frame (n / fps), so the step buttons land on consecutive frames.
 *
 * "Use this frame" submits the time in the hidden field. Without JavaScript
 * that's the default (or saved) frame, which is still a valid choice.
 */
(function () {
    'use strict';

    var root = document.getElementById('vp-poster');
    if (!root) return;

    function $(id) { return document.getElementById(id); }

    var frameUrl = root.dataset.frameUrl;
    var last = Number(root.dataset.last);
    var fps = Number(root.dataset.fps) || 30;
    var range = $('vp-poster-range');
    var img = $('vp-poster-img');
    var stage = img.closest('.vp-stage');
    var status = $('vp-poster-status');
    var clock = $('vp-poster-clock');
    var frameLabel = $('vp-poster-frame');
    var field = $('vp-poster-time');
    var thumbs = Array.prototype.slice.call(root.querySelectorAll('[data-vp-thumb]'));
    var frames = Math.round(last * fps) + 1;

    var current = Number(field.value);
    var wanted = null;   // the exact frame last asked for; older answers are ignored
    var timer = null;

    function snap(seconds) {
        return Math.min(last, Math.max(0, Math.round(seconds * fps) / fps));
    }

    function frameSrc(seconds, size) {
        return frameUrl + '?t=' + seconds.toFixed(3) + '&size=' + size;
    }

    function formatClock(seconds) {
        var minutes = Math.floor(seconds / 60);
        var rest = seconds - minutes * 60;
        return minutes + ':' + (rest < 10 ? '0' : '') + rest.toFixed(3);
    }

    function nearestThumb(seconds) {
        var best = null;
        thumbs.forEach(function (thumb) {
            if (!best || Math.abs(thumb.dataset.vpThumb - seconds) < Math.abs(best.dataset.vpThumb - seconds)) best = thumb;
        });
        return best;
    }

    function show(seconds) {
        current = seconds;
        field.value = seconds.toFixed(3);
        range.value = seconds;
        var text = formatClock(seconds);
        clock.textContent = text;
        range.setAttribute('aria-valuetext', text);
        frameLabel.textContent = 'frame ' + (Math.round(seconds * fps) + 1) + ' of ' + frames;
        thumbs.forEach(function (thumb) {
            thumb.classList.toggle('is-active', Math.abs(thumb.dataset.vpThumb - seconds) < 0.5 / fps);
            thumb.setAttribute('aria-pressed', String(thumb.classList.contains('is-active')));
        });
    }

    function setStatus(text) {
        status.textContent = text || '';
        status.hidden = !text;
    }

    function loadExact(seconds) {
        var src = frameSrc(seconds, 'preview');
        if (img.getAttribute('src') === src) {
            stage.classList.remove('is-loading');
            setStatus('');
            return;
        }
        wanted = src;
        stage.classList.add('is-loading');
        setStatus('Loading the frame…');
        var loader = new Image();
        loader.onload = function () {
            if (wanted !== src) return;
            img.src = src;
            img.alt = 'The frame at ' + formatClock(seconds);
            stage.classList.remove('is-loading');
            setStatus('');
        };
        loader.onerror = function () {
            if (wanted !== src) return;
            stage.classList.remove('is-loading');
            setStatus("Couldn't load this frame. Try another one, or reload the page.");
        };
        loader.src = src;
    }

    function settle(seconds, delay) {
        show(seconds);
        window.clearTimeout(timer);
        timer = window.setTimeout(function () { loadExact(seconds); }, delay);
    }

    range.addEventListener('input', function () {
        var seconds = snap(Number(range.value));
        show(seconds);
        var nearest = nearestThumb(seconds);
        var stand = nearest && nearest.querySelector('img');
        if (stand && stand.complete && stand.naturalWidth) {
            wanted = null;
            img.src = stand.src;
            stage.classList.add('is-loading');
            setStatus('');
        }
    });
    // Fires when the slider is let go, and on each arrow-key step.
    range.addEventListener('change', function () { settle(snap(Number(range.value)), 150); });

    root.querySelectorAll('[data-vp-step]').forEach(function (button) {
        button.addEventListener('click', function () {
            var step = button.dataset.vpStep;  // "-1s", "+1f"...
            var amount = parseFloat(step);
            var delta = step.slice(-1) === 'f' ? amount / fps : amount;
            // Quick taps wait for the last one before loading.
            settle(snap(current + delta), 250);
        });
    });

    thumbs.forEach(function (thumb) {
        thumb.addEventListener('click', function () { settle(snap(Number(thumb.dataset.vpThumb)), 0); });
    });

    show(current);
})();
