/* Casa video pipeline: page 1's chunked upload (with its optional title,
 * sent at start), Resume and Finish, the
 * details page's progress for the fingerprint and both copies, the duplicate
 * warnings, and the confirm prompt on Cancel forms.
 *
 * The protocol is described in video_pipeline/views_upload.py: start, then one
 * PUT per chunk naming its offset, then finish. The server replies to every
 * chunk with the offset it wants next, so after any hiccup the upload carries
 * on from wherever the server says it is.
 */
(function () {
    'use strict';

    // Forms with data-vp-confirm ask first (Cancel buttons).
    document.addEventListener('submit', function (event) {
        var question = event.target.getAttribute && event.target.getAttribute('data-vp-confirm');
        if (question && !window.confirm(question)) event.preventDefault();
    });

    // Earlier uploads of the same file, as list items: a link to each, and
    // where it stands. Used by the duplicate warnings on page 1 and pages 2 and 4.
    function listEarlier(list, earlier) {
        list.replaceChildren();
        earlier.forEach(function (other) {
            var item = document.createElement('li');
            var name = document.createElement(other.url ? 'a' : 'span');
            name.className = other.url ? 'alert-link text-break' : 'text-break';
            if (other.url) name.href = other.url;
            name.textContent = other.name;
            item.append(name, ', ' + other.status);
            list.append(item);
        });
    }

    // ---- Details page: the fingerprint and copies, refreshed from status.json

    var copies = document.getElementById('vp-copies');
    if (copies) watchCopies(copies);

    function watchCopies(panel) {
        var POLL_MS = 2000;
        var RETRY_MS = 10000;  // after a failed request (server restarting, Wi-Fi gone)
        var url = panel.dataset.statusUrl;

        function setText(el, text) {
            el.textContent = text || '';
            el.hidden = !text;
        }

        function render(status) {
            status.encodes.forEach(function (row) {
                var el = panel.querySelector('[data-vp-row="' + row.key + '"]');
                if (!el) return;
                el.querySelector('[data-vp-text]').textContent = row.text;
                var wrap = el.querySelector('[data-vp-bar]');
                var bar = wrap.firstElementChild;
                bar.style.width = row.progress + '%';
                wrap.setAttribute('aria-valuenow', row.progress);
                bar.classList.toggle('bg-success', row.state === 'done');
                bar.classList.toggle('bg-danger', row.state === 'failed');
                bar.classList.toggle('progress-bar-striped', row.state === 'running');
                bar.classList.toggle('progress-bar-animated', row.state === 'running');
                setText(el.querySelector('[data-vp-detail]'), row.detail);
                setText(el.querySelector('[data-vp-error]'), row.error);
            });
            document.getElementById('vp-retry').hidden = !status.failed;
            var warning = document.getElementById('vp-worker-warning');
            if (warning) warning.hidden = status.worker.running;
            var duplicates = document.getElementById('vp-duplicates');
            if (duplicates && status.duplicates) {
                listEarlier(duplicates.querySelector('[data-vp-duplicate-list]'), status.duplicates);
                duplicates.hidden = !status.duplicates.length;
            }
        }

        function poll() {
            fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
                .then(function (response) {
                    // Logged out, or the job is gone: reloading shows which.
                    if (response.status === 403 || response.status === 404) return { state: 'gone' };
                    if (!response.ok) throw new Error(response.status);
                    return response.json();
                })
                .then(function (status) {
                    // Canceled or moved on in another tab: the page itself says what happened.
                    if (status.state !== 'editing' && status.state !== 'queued') {
                        window.location.reload();
                        return;
                    }
                    render(status);
                    if (status.busy) window.setTimeout(poll, POLL_MS);
                }, function () {
                    window.setTimeout(poll, RETRY_MS);
                });
        }

        if (panel.dataset.busy === '1') window.setTimeout(poll, POLL_MS);
    }

    // ---- Page 1: the upload box

    var box = document.getElementById('vp-upload');
    if (!box) return;

    var RETRY_DELAYS = [2000, 5000, 15000];  // each failed chunk is retried up to 3 times
    var STALL_MS = 60000;                     // no progress for this long: abort and retry the chunk
    var SPEED_WINDOW_MS = 10000;              // how much history the speed figure averages

    var csrf = box.dataset.csrf;
    var startUrl = box.dataset.startUrl;
    var checkUrl = box.dataset.checkUrl;
    var maxBytes = Number(box.dataset.maxBytes);
    var extensions = box.dataset.extensions.split(' ');

    function $(id) { return document.getElementById(id); }
    var drop = $('vp-drop');
    var fileInput = $('vp-file');
    var resumeInput = $('vp-resume-file');
    var panels = { pick: $('vp-pick'), selected: $('vp-selected'), progress: $('vp-progress') };
    var bar = $('vp-bar');
    var barWrap = $('vp-bar-wrap');
    var progressText = $('vp-progress-text');
    var cancelButton = $('vp-cancel');
    var message = $('vp-message');
    var earlier = $('vp-earlier');
    var titleInput = $('vp-title');

    var chosen = null;        // the file picked, not yet sent
    var current = null;       // the upload under way
    var resumeTarget = null;  // the Unfinished row whose Resume upload was clicked
    var wakeLock = null;

    // ---- Formatting

    function formatBytes(n) {  // the same units as Django's filesizeformat
        var units = ['bytes', 'KB', 'MB', 'GB', 'TB'];
        var i = 0;
        while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
        return i === 0 ? n + ' bytes' : n.toFixed(1) + ' ' + units[i];
    }

    function formatTime(seconds) {
        if (!isFinite(seconds) || seconds < 0) return '';
        if (seconds < 60) return Math.ceil(seconds) + ' s';
        var minutes = Math.ceil(seconds / 60);
        if (minutes < 60) return minutes + ' min';
        return Math.floor(minutes / 60) + ' h ' + (minutes % 60) + ' min';
    }

    function percent(sent, size) {
        // Never 100 until the last byte is in.
        return size > 0 ? Math.min(sent >= size ? 100 : 99, Math.floor(sent * 100 / size)) : 100;
    }

    // ---- Panels and messages

    function show(name) {
        Object.keys(panels).forEach(function (key) { panels[key].hidden = key !== name; });
    }

    function say(text, kind) {
        message.className = 'alert mt-3 mb-0 alert-' + (kind || 'danger');
        message.textContent = text || '';
        message.hidden = !text;
    }

    function setProgress(sent, size, text) {
        var pct = percent(sent, size);
        bar.style.width = pct + '%';
        barWrap.setAttribute('aria-valuenow', pct);
        progressText.textContent = text;
    }

    // ---- Errors

    function failure(text, props) {
        var err = new Error(text);
        Object.keys(props || {}).forEach(function (key) { err[key] = props[key]; });
        return err;
    }

    function serverSaid(status) {
        if (status === 413) {
            return 'The server refused a chunk as too large (413). nginx needs client_max_body_size 40m for /videos/.';
        }
        if (status === 502 || status === 503 || status === 504) return "Casa isn't answering right now (" + status + ').';
        return 'The server answered ' + status + '.';
    }

    function httpFailure(status, data) {
        var err = failure((data && data.error) || serverSaid(status), { status: status });
        // Final: retrying the same request can't help. Either the job itself is
        // over (canceled, not a video), or the request is wrong. 5xx, and a
        // 400 that names an offset (a chunk that arrived short), are retried.
        if (data && data.state && data.state !== 'uploading') err.final = true;
        else if (status === 400) err.final = !(data && typeof data.offset === 'number');
        else if (status < 500 || status === 507) err.final = true;
        return err;
    }

    function parseJSON(text) {
        try { return JSON.parse(text); } catch (e) { return null; }
    }

    function request(url, method, body) {
        var options = {
            method: method,
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json', 'X-CSRFToken': csrf },
        };
        if (body !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        return fetch(url, options).then(function (resp) {
            return resp.text().then(function (text) {
                var data = parseJSON(text);
                if (resp.ok && data) return data;
                throw httpFailure(resp.status, data);
            });
        }, function () {
            throw failure("Couldn't reach Casa. Check the connection.");
        });
    }

    // ---- Keeping a phone awake while it uploads (Screen Wake Lock API)

    function keepAwake() {
        if (!('wakeLock' in navigator) || wakeLock) return;
        navigator.wakeLock.request('screen').then(function (lock) {
            if (!current) { lock.release(); return; }
            wakeLock = lock;
            lock.addEventListener('release', function () { wakeLock = null; });
        }).catch(function () { /* not allowed right now: the upload carries on regardless */ });
    }

    function letSleep() {
        if (wakeLock) wakeLock.release();
        wakeLock = null;
    }

    // The browser drops the lock when the page is hidden. Take it back on return.
    document.addEventListener('visibilitychange', function () {
        if (current && document.visibilityState === 'visible') keepAwake();
    });

    // Closing the tab pauses the upload. Resume upload picks it up again, but ask first.
    window.addEventListener('beforeunload', function (event) {
        if (current && !current.canceled) {
            event.preventDefault();
            event.returnValue = '';
        }
    });

    // ---- Choosing a file

    function problemWith(file) {
        var dot = file.name.lastIndexOf('.');
        var ext = dot > 0 ? file.name.slice(dot).toLowerCase() : '';
        if (extensions.indexOf(ext) === -1) {
            return file.name + " isn't a video type Casa accepts (" +
                extensions.map(function (e) { return e.slice(1); }).join(' ') + ').';
        }
        if (file.size <= 0) return file.name + ' is empty.';
        if (file.size > maxBytes) {
            return file.name + ' is ' + formatBytes(file.size) + ', over the ' + formatBytes(maxBytes) + ' limit.';
        }
        return null;
    }

    function choose(file) {
        if (current || fileInput.disabled) return;
        var problem = problemWith(file);
        if (problem) {
            say(problem);
            show('pick');
            return;
        }
        say('');
        chosen = file;
        $('vp-selected-name').textContent = file.name;
        $('vp-selected-size').textContent = formatBytes(file.size);
        earlier.hidden = true;
        show('selected');
        $('vp-start').focus();
        checkEarlier(file);
    }

    // Before anything is sent: has a file with this name and size been
    // uploaded already? Only a warning, so a failed check is ignored.
    function checkEarlier(file) {
        var query = new URLSearchParams({ filename: file.name, size: String(file.size) });
        fetch(checkUrl + '?' + query, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
            .then(function (resp) { return resp.ok ? resp.json() : null; })
            .then(function (data) {
                if (chosen !== file || !data || !data.earlier || !data.earlier.length) return;
                listEarlier(earlier.querySelector('[data-vp-duplicate-list]'), data.earlier);
                earlier.hidden = false;
            }, function () { /* the upload doesn't depend on it */ });
    }

    fileInput.addEventListener('change', function () {
        if (fileInput.files.length) choose(fileInput.files[0]);
        fileInput.value = '';  // so picking the same file again still counts as a change
    });

    ['dragenter', 'dragover'].forEach(function (type) {
        drop.addEventListener(type, function (event) {
            event.preventDefault();
            if (!fileInput.disabled) drop.classList.add('is-over');
        });
    });
    ['dragleave', 'drop'].forEach(function (type) {
        drop.addEventListener(type, function (event) {
            event.preventDefault();
            drop.classList.remove('is-over');
        });
    });
    drop.addEventListener('drop', function (event) {
        var files = event.dataTransfer && event.dataTransfer.files;
        if (files && files.length) choose(files[0]);
    });
    // A file dropped beside the drop zone would otherwise open in the tab.
    window.addEventListener('dragover', function (event) { event.preventDefault(); });
    window.addEventListener('drop', function (event) { event.preventDefault(); });

    $('vp-repick').addEventListener('click', function () {
        chosen = null;
        show('pick');
        fileInput.click();
    });

    $('vp-start').addEventListener('click', function () {
        if (chosen) upload(chosen, null);
    });

    // Enter (Go on a phone's keyboard) in the title starts the upload.
    titleInput.addEventListener('keydown', function (event) {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        if (chosen) upload(chosen, null);
    });

    // ---- Sending

    function upload(file, info) {
        var job = { file: file, info: null, xhr: null, canceled: false, samples: [] };
        // Resume upload, from the Unfinished list, keeps the title the upload already has.
        var title = info ? '' : titleInput.value.trim();
        current = job;
        chosen = null;
        say('');
        $('vp-progress-name').textContent = (title ? title + ' · ' : '') + file.name + ' · ' + formatBytes(file.size);
        cancelButton.disabled = false;
        show('progress');
        setProgress(info ? info.offset : 0, file.size, 'Starting…');
        keepAwake();

        var started = info ? Promise.resolve(info)
            : request(startUrl, 'POST', { filename: file.name, size: file.size, title: title });
        started.then(function (data) {
            job.info = data;
            if (job.canceled) {
                // Cancel was clicked while the job was being created.
                return request(data.cancel_url, 'POST', {}).then(function () { throw failure('canceled'); });
            }
            if (data.state !== 'uploading') {
                throw failure('This upload is ' + data.state + ', so it takes no more data.', { final: true });
            }
            if (data.resumed) {
                say('Resuming the upload you started earlier, from ' + percent(data.offset, data.size) + '%.', 'info');
            }
            return sendFrom(job, data.offset);
        }).then(function () {
            cancelButton.disabled = true;
            setProgress(file.size, file.size, 'Checking the video…');
            return request(job.info.finish_url, 'POST', {});
        }).then(function (done) {
            current = null;  // leaving the page now shouldn't ask
            letSleep();
            window.location.href = done.next;
        }).catch(function (err) {
            current = null;
            letSleep();
            if (job.canceled) {
                // If the Cancel button sent the cancel itself, it reloads once that's done.
                if (!job.cancelSent) window.location.reload();
                return;
            }
            say(err.message + (err.paused
                ? ' The upload is paused. Pick the same file again, here or with Resume upload, to carry on from ' +
                  percent(job.sent || 0, file.size) + '%.'
                : ''));
            show('pick');
        });
    }

    function sendFrom(job, offset) {
        var size = job.file.size;
        var chunk = job.info.chunk_bytes;
        function next(at) {
            job.sent = at;
            if (job.canceled) return Promise.reject(failure('canceled'));
            if (at >= size) return Promise.resolve();
            return sendChunk(job, at, Math.min(at + chunk, size), 0).then(next);
        }
        return next(offset);
    }

    function sendChunk(job, offset, end, attempt) {
        return putChunk(job, offset, end).catch(function (err) {
            if (job.canceled) throw err;
            if (err.final || attempt >= RETRY_DELAYS.length) {
                err.paused = !err.final;
                throw err;
            }
            var wait = RETRY_DELAYS[attempt];
            setProgress(offset, job.file.size, err.message + ' Trying again in ' + wait / 1000 + ' s (' +
                (attempt + 1) + ' of ' + RETRY_DELAYS.length + ')…');
            return new Promise(function (resolve) { setTimeout(resolve, wait); }).then(function () {
                return sendChunk(job, offset, end, attempt + 1);
            });
        });
    }

    // One chunk, with XMLHttpRequest rather than fetch for its upload progress
    // events. Resolves with the offset the server wants next.
    function putChunk(job, offset, end) {
        return new Promise(function (resolve, reject) {
            var xhr = new XMLHttpRequest();
            var lastProgress = Date.now();
            var stalled = false;
            var watchdog = setInterval(function () {
                if (Date.now() - lastProgress > STALL_MS) {
                    stalled = true;
                    xhr.abort();
                }
            }, 5000);
            function done(fn, value) {
                clearInterval(watchdog);
                job.xhr = null;
                fn(value);
            }

            job.xhr = xhr;
            xhr.open('PUT', job.info.chunk_url + '?offset=' + offset);
            xhr.setRequestHeader('X-CSRFToken', csrf);
            xhr.setRequestHeader('Content-Type', 'application/octet-stream');
            xhr.setRequestHeader('Accept', 'application/json');
            xhr.upload.onprogress = function (event) {
                lastProgress = Date.now();
                track(job, offset + event.loaded);
            };
            xhr.onload = function () {
                var data = parseJSON(xhr.responseText);
                if (xhr.status === 200 && data) return done(resolve, data.offset);
                // A gap: the server has less than we thought. Carry on from its offset.
                if (xhr.status === 409 && data && typeof data.offset === 'number') return done(resolve, data.offset);
                done(reject, httpFailure(xhr.status, data));
            };
            xhr.onerror = function () { done(reject, failure('The connection dropped.')); };
            xhr.onabort = function () {
                done(reject, stalled ? failure('The connection stalled.') : failure('canceled'));
            };
            xhr.send(job.file.slice(offset, end));
        });
    }

    function track(job, sent) {
        var now = Date.now();
        var size = job.file.size;
        var samples = job.samples;
        // A resent chunk goes backwards: start the average again.
        if (samples.length && sent < samples[samples.length - 1][1]) samples.length = 0;
        samples.push([now, sent]);
        while (samples.length > 2 && now - samples[0][0] > SPEED_WINDOW_MS) samples.shift();

        var parts = [percent(sent, size) + '% of ' + formatBytes(size)];
        var elapsed = (now - samples[0][0]) / 1000;
        if (elapsed >= 1) {
            var speed = (sent - samples[0][1]) / elapsed;
            if (speed > 0) parts.push(formatBytes(speed) + '/s', formatTime((size - sent) / speed) + ' left');
        }
        setProgress(sent, size, parts.join(' · '));
    }

    cancelButton.addEventListener('click', function () {
        var job = current;
        if (!job || !window.confirm('Cancel this upload and delete what has been sent?')) return;
        job.canceled = true;
        cancelButton.disabled = true;
        setProgress(job.sent || 0, job.file.size, 'Canceling…');
        if (job.xhr) job.xhr.abort();
        // Without job.info the job is still being created. Once it is, the
        // start handler above cancels it.
        if (job.info) {
            job.cancelSent = true;
            request(job.info.cancel_url, 'POST', {}).then(function () {
                window.location.reload();
            }, function (err) {
                say(err.message);
            });
        }
    });

    // ---- Unfinished list: Resume upload and Finish upload

    document.querySelectorAll('[data-vp-resume]').forEach(function (button) {
        button.addEventListener('click', function () {
            if (current) return;
            resumeTarget = {
                url: button.dataset.vpResume,
                filename: button.dataset.filename,
                size: Number(button.dataset.size),
            };
            resumeInput.click();
        });
    });

    resumeInput.addEventListener('change', function () {
        var file = resumeInput.files[0];
        var target = resumeTarget;
        resumeInput.value = '';
        resumeTarget = null;
        if (!file || !target) return;
        box.scrollIntoView({ behavior: 'smooth', block: 'start' });
        if (file.name.trim() !== target.filename || file.size !== target.size) {
            say("That isn't the same file. To resume, pick " + target.filename + ' (' + formatBytes(target.size) + ').');
            return;
        }
        request(target.url, 'GET').then(function (info) {
            upload(file, info);
        }, function (err) {
            say(err.message);
        });
    });

    document.querySelectorAll('[data-vp-finish]').forEach(function (button) {
        button.addEventListener('click', function () {
            var label = button.textContent;
            button.disabled = true;
            button.textContent = 'Checking…';
            request(button.dataset.vpFinish, 'POST', {}).then(function (done) {
                window.location.href = done.next;
            }, function (err) {
                say(err.message);
                box.scrollIntoView({ behavior: 'smooth', block: 'start' });
                button.disabled = false;
                button.textContent = label;
            });
        });
    });
})();
