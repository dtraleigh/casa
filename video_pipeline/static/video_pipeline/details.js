/* Casa video pipeline: the details page's form.
 *
 * - Albums and tags: searchable lists (Tom Select). Typing a name that isn't
 *   there offers to create it, marked "new". A name that exists in another
 *   capitalization isn't offered: the existing one is.
 * - The dates and locations found in the file fill their fields on a tap.
 * - The folder pickers browse the archive root through the folders
 *   endpoint, which lists folders only, and can make a new folder.
 * - The preview of where the files go follows the pickers and the base name.
 * - With a title from page 1, the base name follows Date taken until it's
 *   edited by hand.
 *
 * Without JavaScript the form still saves what's in it.
 */
(function () {
    'use strict';

    var form = document.getElementById('vp-details');
    if (!form) return;

    var MAX_NAME = 200;
    var foldersUrl = form.dataset.foldersUrl;
    var folderNewUrl = form.dataset.folderNewUrl;
    var csrf = form.dataset.csrf;
    var archiveExtension = form.dataset.archiveExtension;
    var baseInput = document.getElementById('id_base_name');
    var dateInput = document.getElementById('id_date_shot');

    function tidy(text) {
        return text.trim().replace(/\s+/g, ' ');
    }

    // ---- Albums and tags

    if (window.TomSelect) {
        form.querySelectorAll('[data-vp-picks]').forEach(function (select) {
            var noun = select.dataset.vpPicks;
            var picks = new window.TomSelect(select, {
                plugins: ['remove_button'],
                persist: false,
                maxOptions: null,
                closeAfterSelect: true,
                create: function (input) {
                    var name = tidy(input);
                    return { value: 'new:' + name, text: name };
                },
                createFilter: function (input) {
                    var name = tidy(input).toLowerCase();
                    if (!name || name.length > MAX_NAME) return false;
                    var options = this.options;
                    return !Object.keys(options).some(function (key) {
                        return String(options[key].text).toLowerCase() === name;
                    });
                },
                render: {
                    option_create: function (data, escape) {
                        return '<div class="create">Create the ' + noun + ' <strong>' + escape(tidy(data.input)) + '</strong></div>';
                    },
                    item: function (data, escape) {
                        var isNew = String(data.value).indexOf('new:') === 0;
                        return '<div>' + escape(data.text) +
                            (isNew ? ' <span class="badge text-bg-info ms-1">new</span>' : '') + '</div>';
                    },
                    no_results: function () {
                        return '<div class="no-results">Type a name to create it.</div>';
                    },
                },
            });
            if (select.classList.contains('is-invalid')) picks.wrapper.classList.add('is-invalid');
        });
    }

    // ---- Dates and locations found in the file

    form.querySelectorAll('[data-vp-date]').forEach(function (button) {
        button.addEventListener('click', function () {
            dateInput.value = button.dataset.vpDate;
            dateInput.dispatchEvent(new Event('input', { bubbles: true }));
        });
    });

    form.querySelectorAll('[data-vp-coords]').forEach(function (button) {
        button.addEventListener('click', function () {
            document.getElementById('id_coordinates').value = button.dataset.vpCoords;
        });
    });

    // ---- Where the files go

    function safeBase(text) {
        // The same replacements the server makes (folders.safe_base).
        var cleaned = text.replace(/[\x00-\x1f<>:"\/\\|?*]/g, '_').trim().replace(/[. ]+$/, '');
        return cleaned.slice(0, MAX_NAME).replace(/[. ]+$/, '') || 'video';
    }

    function pickedDisplay(field) {
        var input = form.querySelector('input[name="' + field + '"]');
        return input.closest('[data-vp-picker]').querySelector('[data-vp-picked-display]').textContent;
    }

    function updatePreview() {
        var base = safeBase(baseInput.value);
        var set = function (key, text) { form.querySelector('[data-vp-preview="' + key + '"]').textContent = text; };
        set('archive', pickedDisplay('archive_dir') + '\\' + base + archiveExtension);
        set('plex', pickedDisplay('plex_dir') + '\\' + base + '_n.mp4');
        set('web', base + '_web.mp4');
        set('poster', base + '_web.jpg');
    }

    baseInput.addEventListener('input', updatePreview);
    updatePreview();

    // With a title from page 1 the base filename is "<title> - <date taken>"
    // (the title alone while there's no date). It follows the date for as
    // long as it still reads that way, so editing it by hand stops that. The
    // server made the title's part safe, so nothing is cleaned here.
    if (baseInput.dataset.vpTitleAlone !== undefined) {
        var titled = function (day) {
            return day ? baseInput.dataset.vpTitleDated + ' - ' + day : baseInput.dataset.vpTitleAlone;
        };
        var lastDay = dateInput.value;
        var followDate = function () {
            if (dateInput.value === lastDay) return;
            if (baseInput.value === titled(lastDay)) {
                baseInput.value = titled(dateInput.value);
                updatePreview();
            }
            lastDay = dateInput.value;
        };
        dateInput.addEventListener('input', followDate);
        dateInput.addEventListener('change', followDate);
    }

    // ---- Folder pickers

    function readJson(response) {
        return response.json().catch(function () { return {}; }).then(function (data) {
            if (response.ok) return data;
            if (response.status === 403) {
                throw new Error("You've been logged out. Log in again in another tab, then try again: " +
                                "what you've typed here isn't saved yet.");
            }
            throw new Error(data.error || 'The server answered ' + response.status + '.');
        });
    }

    function initPicker(picker) {
        var pathInput = picker.querySelector('[data-vp-picked-path]');
        var shown = picker.querySelector('[data-vp-picked-display]');
        var browseButton = picker.querySelector('[data-vp-browse]');
        // Locked after Edit details (the files are already in these folders): nothing to browse.
        if (!browseButton) return;
        var browser = picker.querySelector('[data-vp-browser]');
        var crumbs = picker.querySelector('[data-vp-crumbs]');
        var list = picker.querySelector('[data-vp-list]');
        var error = picker.querySelector('[data-vp-picker-error]');
        var nameInput = picker.querySelector('[data-vp-new-name]');
        var current = null;  // the listing on screen

        function showError(text) {
            error.textContent = text || '';
            error.hidden = !text;
        }

        function render(listing) {
            current = listing;
            crumbs.textContent = '';
            listing.crumbs.forEach(function (crumb, i) {
                var item = document.createElement('li');
                item.className = 'breadcrumb-item';
                if (i === listing.crumbs.length - 1) {
                    item.classList.add('active');
                    item.setAttribute('aria-current', 'page');
                    item.textContent = crumb.name;
                } else {
                    var link = document.createElement('a');
                    link.href = '#';
                    link.textContent = crumb.name;
                    link.addEventListener('click', function (event) {
                        event.preventDefault();
                        open(crumb.path);
                    });
                    item.appendChild(link);
                }
                crumbs.appendChild(item);
            });

            list.textContent = '';
            if (!listing.folders.length) {
                var empty = document.createElement('div');
                empty.className = 'list-group-item small text-body-secondary';
                empty.textContent = 'No folders in here.';
                list.appendChild(empty);
            }
            listing.folders.forEach(function (folder) {
                var button = document.createElement('button');
                button.type = 'button';
                button.className = 'list-group-item list-group-item-action vp-tap d-flex align-items-center text-break';
                var icon = document.createElement('i');
                icon.className = 'bi bi-folder me-2 flex-shrink-0';
                icon.setAttribute('aria-hidden', 'true');
                button.appendChild(icon);
                button.appendChild(document.createTextNode(folder.name));
                button.addEventListener('click', function () { open(folder.path); });
                list.appendChild(button);
            });
        }

        function open(path) {
            showError('');
            return fetch(foldersUrl + '?path=' + encodeURIComponent(path), {
                credentials: 'same-origin', headers: { Accept: 'application/json' },
            }).then(readJson).then(render, function (err) {
                showError(err.message);
                // A folder that's gone (renamed from Windows): start again at the root.
                if (path) return open('').then(function () { showError(err.message); });
            });
        }

        function choose(listing) {
            pathInput.value = listing.path;
            shown.textContent = listing.display;
            shown.classList.remove('text-danger');
            updatePreview();
        }

        function close() {
            browser.hidden = true;
            browseButton.setAttribute('aria-expanded', 'false');
        }

        function create() {
            var name = nameInput.value.trim();
            if (!current) return;
            if (!name) {
                showError('Type a name for the new folder.');
                return;
            }
            showError('');
            fetch(folderNewUrl, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRFToken': csrf },
                body: JSON.stringify({ parent: current.path, name: name }),
            }).then(readJson).then(function (listing) {
                // Made, selected, and opened, so another New folder nests inside it.
                nameInput.value = '';
                render(listing);
                choose(listing);
            }, function (err) {
                showError(err.message);
            });
        }

        browseButton.addEventListener('click', function () {
            if (!browser.hidden) {
                close();
                return;
            }
            browser.hidden = false;
            browseButton.setAttribute('aria-expanded', 'true');
            open(pathInput.value);
        });
        picker.querySelector('[data-vp-root]').addEventListener('click', function () { open(''); });
        picker.querySelector('[data-vp-select]').addEventListener('click', function () {
            if (!current) return;
            choose(current);
            close();
        });
        picker.querySelector('[data-vp-close]').addEventListener('click', close);
        picker.querySelector('[data-vp-new]').addEventListener('click', create);
        nameInput.addEventListener('keydown', function (event) {
            // Enter makes the folder rather than submitting the whole form.
            if (event.key === 'Enter') {
                event.preventDefault();
                create();
            }
        });
    }

    form.querySelectorAll('[data-vp-picker]').forEach(initPicker);
})();
