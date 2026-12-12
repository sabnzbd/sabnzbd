/**
    Model behind the full-width search tab (#search-tab) - the File-First concept.

    One row per release, one click to the queue. The search fans out across
    the configured indexers (Atimto primary, binsearch fallback); results
    carry media-type chips and honest tri-state fields, and grabbing an
    Atimto release builds the NZB server-side (mode=nzbsearch&name=grab).

    The tab pane stays in the DOM, so query, filters and scroll position
    survive a switch to Queue/History; preferences ride the persist plugin.
**/
function SearchModel(parent) {
    var self = this;
    self.parent = parent;

    /***
        Preferences (persist: they survive a reload and a tab switch)
    ***/
    self.searchTerm = ko.observable('').extend({ persist: 'searchTabTerm' });
    self.textFilter = ko.observable('').extend({ persist: 'searchTabFilter' });
    self.mediaType = ko.observable('').extend({ persist: 'searchTabMediaType' });
    self.hideErotic = ko.observable(true).extend({ persist: 'searchTabHideErotic' });
    self.germanFirst = ko.observable(false).extend({ persist: 'searchTabGermanFirst' });
    self.minSizeMb = ko.observable('').extend({ persist: 'searchTabMinSize' });
    self.maxAgeDays = ko.observable('').extend({ persist: 'searchTabMaxAge' });
    self.sortField = ko.observable('age').extend({ persist: 'searchTabSortField' });
    self.sortDesc = ko.observable(true).extend({ persist: 'searchTabSortDesc' });
    self.showMoreFilters = ko.observable(false);
    self.showPasswords = ko.observable(false);

    /***
        Result state
    ***/
    self.results = ko.observableArray([]);
    self.indexerStatus = ko.observableArray([]);
    self.capped = ko.observable(false);
    self.totalAvailable = ko.observable(0);
    self.isSearching = ko.observable(false);
    self.hasSearched = ko.observable(false);
    self.grabbedMap = {}; // filegroup_id (string) -> 'queued' | 'history'
    self.grabbedVersion = ko.observable(0); // bumped to re-render the grabbed badges
    self.savedPasswords = ko.observableArray([]);
    self.passwordsLoaded = ko.observable(false);

    /***
        Saved searches (journey H): server-side store, star button
    ***/
    self.savedSearches = ko.observableArray([]);
    self.savedSearchesLoaded = ko.observable(false);
    self.showSavedSearches = ko.observable(false);
    self.showSaveForm = ko.observable(false);
    self.saveTitle = ko.observable('');
    self.saveNotify = ko.observable(true);
    self.renamingTitle = ko.observable('');
    self.renewTitle = ko.observable('');
    self.pendingSeenTitle = ''; // set by openSaved; consumed by runSearch's done handler
    self.configuredIndexers = ko.observableArray([]);
    self.capabilitiesLoaded = ko.observable(false);

    /***
        Detail area: the row whose detail panel is open (at most one)
    ***/
    self.detailRow = ko.observable(null);

    // Race protection: only the newest search response may land (concept A2)
    var searchRequestId = 0;
    var capabilitiesRequested = false;

    /***
        Computeds
    ***/

    // Indexer errors only - green checkmarks are noise (concept A5)
    self.indexerErrors = ko.pureComputed(function () {
        return ko.utils.arrayFilter(self.indexerStatus(), function (status) {
            return !status.ok;
        });
    });

    self.fallbackActive = ko.pureComputed(function () {
        var found = false;
        ko.utils.arrayForEach(self.indexerStatus(), function (status) {
            if (status.fallback) found = true;
        });
        return found;
    });

    // Media-type chips with live counts; "Other" stays visible when present.
    // The counts match the table rows: erotic rows hidden by the default
    // switch do not inflate the chip numbers.
    var MEDIA_ORDER = ['video', 'audio', 'books', 'images', 'games', 'software', 'other'];
    self.mediaChips = ko.pureComputed(function () {
        self.hideErotic(); // dependency: recount when the switch toggles
        var visible = ko.utils.arrayFilter(self.results(), function (row) {
            return !(self.hideErotic() && row.erotic);
        });
        var counts = {};
        ko.utils.arrayForEach(visible, function (row) {
            var type = row.mediaType || 'other';
            counts[type] = (counts[type] || 0) + 1;
        });
        var chips = [{ value: '', label: glitterTranslate.search.mediaTypes[''], count: visible.length }];
        for (var i = 0; i < MEDIA_ORDER.length; i++) {
            var type = MEDIA_ORDER[i];
            if (counts[type]) {
                chips.push({ value: type, label: glitterTranslate.search.mediaTypes[type], count: counts[type] });
            }
        }
        return chips;
    });

    self.eroticHiddenCount = ko.observable(0);

    // The visible rows: media chip, size/age limits, text filter with
    // -exclusions, erotic hiding (counted), then the user's sort (concept A4)
    self.filteredResults = ko.pureComputed(function () {
        self.grabbedVersion(); // dependency: re-render badges after a grab
        var include = [];
        var exclude = [];
        ko.utils.arrayForEach(self.textFilter().toLowerCase().trim().split(/\s+/), function (token) {
            if (!token) return;
            if (token.charAt(0) === '-') {
                if (token.length > 1) exclude.push(token.slice(1));
            } else {
                include.push(token);
            }
        });
        var media = self.mediaType();
        var minSize = parseFloat(self.minSizeMb());
        var maxAgeDays = parseFloat(self.maxAgeDays());
        var nowSeconds = Math.floor(Date.now() / 1000);
        var eroticHidden = 0;
        var rows = [];
        ko.utils.arrayForEach(self.results(), function (row) {
            if (self.hideErotic() && row.erotic) {
                eroticHidden += 1;
                return;
            }
            if (media && row.mediaType !== media) return;
            if (!isNaN(minSize) && row.size < minSize * 1024 * 1024) return;
            if (!isNaN(maxAgeDays) && maxAgeDays >= 0 && row.ageTs > 0 && row.ageTs < nowSeconds - maxAgeDays * 86400) return;
            var title = row.title.toLowerCase();
            var i;
            for (i = 0; i < include.length; i++) {
                if (title.indexOf(include[i]) === -1) return;
            }
            for (i = 0; i < exclude.length; i++) {
                if (title.indexOf(exclude[i]) !== -1) return;
            }
            rows.push(row);
        });
        self.eroticHiddenCount(eroticHidden);

        // "Deutsch zuerst" (concept A4): recognized German hits sort to the
        // top as the FIRST criterion, unclear hits stay visible; within both
        // groups the user's sort applies.
        var field = self.sortField();
        var direction = self.sortDesc() ? -1 : 1;
        var germanFirst = self.germanFirst();
        rows.sort(function (a, b) {
            if (germanFirst) {
                var germanDiff = (isGermanRow(b) ? 1 : 0) - (isGermanRow(a) ? 1 : 0);
                if (germanDiff !== 0) return germanDiff;
            }
            if (field === 'title') return direction * a.title.localeCompare(b.title);
            var valueA, valueB;
            if (field === 'size') {
                valueA = a.size;
                valueB = b.size;
            } else if (field === 'files') {
                valueA = a.countFiles;
                valueB = b.countFiles;
            } else if (field === 'comments') {
                valueA = a.numComments;
                valueB = b.numComments;
            } else {
                valueA = a.ageTs;
                valueB = b.ageTs;
            }
            if (valueA === valueB) return 0;
            return direction * (valueA < valueB ? -1 : 1);
        });
        return rows;
    });

    self.filtersActive = ko.pureComputed(function () {
        return (
            self.textFilter().trim() !== '' ||
            self.mediaType() !== '' ||
            self.minSizeMb().trim() !== '' ||
            self.maxAgeDays().trim() !== '' ||
            // The erotic hiding counts as active only while it hides something,
            // so the default state keeps the "X hidden (show)" note reachable.
            (self.hideErotic() && self.eroticHiddenCount() > 0)
        );
    });

    self.filterStatusText = ko.pureComputed(function () {
        return glitterTranslate.search.filterStatus
            .replace('%s', self.filteredResults().length)
            .replace('%s', self.results().length);
    });

    self.hasResults = ko.pureComputed(function () {
        return self.results().length > 0;
    });

    // "Currently popular": an empty query is the discover search (concept A1)
    self.isDiscover = ko.pureComputed(function () {
        return self.hasSearched() && self.searchTerm().trim() === '' && self.hasResults();
    });

    // German detection (concept A4, "Deutsch zuerst"): title heuristic plus
    // de.* newsgroups; WEB-DL does NOT count as dual language (only DL does,
    // and Atimto has no language field, so unclear stays visible).
    var GERMAN_RE = /\b(german|deutsch|deutschland)\b/i;
    function isGermanRow(row) {
        return GERMAN_RE.test(row.title) || /^de\./i.test(row.category || '');
    }

    self.showZeroHits = ko.pureComputed(function () {
        return self.hasSearched() && !self.hasResults() && !self.isSearching();
    });

    self.canSearch = ko.pureComputed(function () {
        // An empty term is allowed: it runs the "currently popular" discover
        // search (concept A1); only the running state blocks.
        return !self.isSearching();
    });

    self.noIndexers = ko.pureComputed(function () {
        return self.capabilitiesLoaded() && self.configuredIndexers().length === 0;
    });

    /***
        Actions
    ***/

    // Load the configured indexers once (readiness banner, concept A0)
    self.loadCapabilities = function () {
        if (capabilitiesRequested) return;
        capabilitiesRequested = true;
        callAPI({ mode: 'nzbsearch', name: 'caps' }, 30000).done(function (response) {
            var data = response.nzbsearch || {};
            self.configuredIndexers(data.indexers || []);
            self.capabilitiesLoaded(true);
        }).fail(function () {
            capabilitiesRequested = false;
        });
    };

    self.runSearch = function () {
        if (self.isSearching()) return;
        var term = self.searchTerm().trim();
        self.loadCapabilities();
        var requestId = ++searchRequestId;
        self.isSearching(true);
        // Server side: Atimto needs up to 45 s for a discover search and
        // the binsearch fallback adds 15 s, so give it room.
        callAPI({ mode: 'nzbsearch', search: term }, 65000).done(function (response) {
            if (requestId !== searchRequestId) return; // a newer search already won
            // SABnzbd answers API errors with HTTP 200; surface them instead
            // of showing a silently empty result list.
            if (response && response.error) {
                self.indexerStatus([{ name: 'SABnzbd', kind: '', ok: false, error: response.error, count: 0, capped: false, fallback: false }]);
                self.hasSearched(true);
                return;
            }
            var data = response.nzbsearch || {};
            self.results(ko.utils.arrayMap(data.results || [], function (item) {
                return new SearchResultVM(item, self);
            }));
            self.indexerStatus(data.indexer_status || []);
            var capped = false;
            ko.utils.arrayForEach(data.indexer_status || [], function (status) {
                if (status.capped) capped = true;
            });
            self.capped(capped);
            self.totalAvailable(data.total_available || 0);
            self.hasSearched(true);
            self.refreshGrabbed();
            if (self.pendingSeenTitle) {
                // Opening a saved search: the seen counter restarts from
                // what the user actually sees (concept H, ID-based)
                var seenTitle = self.pendingSeenTitle;
                self.pendingSeenTitle = '';
                self.markSeen(seenTitle);
            }
        }).fail(function () {
            if (requestId !== searchRequestId) return;
            self.indexerStatus([{ name: 'SABnzbd', kind: '', ok: false, error: 'request failed', count: 0, capped: false, fallback: false }]);
            self.hasSearched(true);
        }).always(function () {
            if (requestId === searchRequestId) self.isSearching(false);
        });
    };

    self.submit = self.runSearch;

    self.setSort = function (field) {
        if (self.sortField() === field) {
            self.sortDesc(!self.sortDesc());
        } else {
            self.sortField(field);
            self.sortDesc(field !== 'title'); // newest/largest/most first
        }
    };

    self.setMediaType = function (value) {
        // Clicking the active chip again clears it
        self.mediaType(self.mediaType() === value ? '' : value);
    };

    // "Currently popular" (concept A1): empty query -> Atimto's discover list
    self.runDiscover = function () {
        self.searchTerm('');
        self.runSearch();
    };

    self.toggleGermanFirst = function () {
        self.germanFirst(!self.germanFirst());
    };

    // A new search resets size/text filters - the erotic preference stays (S1)
    self.resetFilters = function () {
        self.textFilter('');
        self.mediaType('');
        self.minSizeMb('');
        self.maxAgeDays('');
    };

    // "Already grabbed" state: queue + post-processing + history (concept B)
    self.refreshGrabbed = function () {
        callAPI({ mode: 'nzbsearch', name: 'grabbed' }, 15000).done(function (response) {
            var data = response.nzbsearch || {};
            var map = {};
            var i;
            for (i = 0; i < (data.queued || []).length; i++) map[String(data.queued[i])] = 'queued';
            for (i = 0; i < (data.history || []).length; i++) {
                if (!map[String(data.history[i])]) map[String(data.history[i])] = 'history';
            }
            self.grabbedMap = map;
            self.grabbedVersion(self.grabbedVersion() + 1);
        });
    };

    // One click to the queue: three button states, locked against double
    // clicks (concept B). A file selection rides along when the detail area
    // narrowed the grab to a subset of the release's files.
    self.grab = function (row) {
        var state = row.grabState();
        if (state === 'grabbing' || state === 'done') return;
        var params = { mode: 'nzbsearch', name: 'grab', query: self.searchTerm() };
        if (row.isAtimto) {
            params.filegroup = row.filegroup_id;
            var selected = row.selectedFileIds();
            if (selected.length > 0 && selected.length < row.files().length) {
                params.files = selected.join(',');
            }
        } else if (row.url) {
            params.url = row.url; // Newznab/binsearch rows: the server fetches the NZB
        } else {
            row.grabState('error');
            return;
        }
        self.sendGrab(row, params);
    };

    // "Probe laden" / single-file grab (concept A6): one file, bypassing
    // the selection - the technical single-file download. A probe is a
    // taste test: it must not lock the release's main grab button.
    self.grabSingleFile = function (row, file) {
        var state = row.grabState();
        if (state === 'grabbing' || state === 'done') return;
        self.sendGrab(
            row,
            {
                mode: 'nzbsearch',
                name: 'grab',
                query: self.searchTerm(),
                filegroup: row.filegroup_id,
                files: String(file.file_id),
            },
            true
        );
    };

    self.sendGrab = function (row, params, isProbe) {
        row.grabState('grabbing');
        if (row.passwordOverride()) params.password = row.passwordOverride();
        callAPI(params, 90000).done(function (data) {
            if (data && data.status) {
                row.nzoIds = data.nzo_ids || [];
                if (isProbe) {
                    // Brief "in queue" feedback, then hand the button back
                    row.grabState('done');
                    setTimeout(function () {
                        if (row.grabState() === 'done') row.grabState('idle');
                    }, 3000);
                } else {
                    row.grabState('done');
                    if (row.filegroup_id !== null) {
                        self.grabbedMap[String(row.filegroup_id)] = 'queued';
                        self.grabbedVersion(self.grabbedVersion() + 1);
                    }
                }
            } else {
                row.grabState('error');
            }
        }).fail(function () {
            row.grabState('error');
        });
    };

    self.undoGrab = function (row) {
        var ids = row.nzoIds || [];
        if (!ids.length) {
            row.grabState('idle');
            return;
        }
        callAPI({ mode: 'queue', name: 'delete', value: ids.join(','), del_files: 1 }, 20000).done(function () {
            row.grabState('idle');
            row.nzoIds = [];
            if (row.filegroup_id !== null) {
                delete self.grabbedMap[String(row.filegroup_id)];
                self.grabbedVersion(self.grabbedVersion() + 1);
            }
        });
    };

    /***
        Detail area (concept A6): the file list loads with the panel; NFO,
        comments and similar are already in the detail answer, collapsed.
        Rows without Atimto origin skip the sections entirely.
    ***/
    self.openDetail = function (row) {
        self.detailRow(row);
        if (!row.isAtimto || row.filesLoaded()) return;
        row.detailLoading(true);
        row.detailError('');
        callAPI({ mode: 'nzbsearch', name: 'detail', filegroup: row.filegroup_id, hints: 1 }, 120000).done(function (response) {
            // API errors arrive with HTTP 200; show them in the panel
            if (response && response.error) {
                row.detailError(response.error);
                row.filesLoaded(true);
                return;
            }
            var data = response.nzbsearch || {};
            row.files(ko.utils.arrayMap(data.files || [], function (file) {
                return new DetailFileVM(file, row);
            }));
            row.filesLoaded(true);
            row.nfo(data.nfo || '');
            row.comments(ko.utils.arrayMap(data.comments || [], function (comment) {
                return new DetailCommentVM(comment);
            }));
            row.passwordHints(ko.utils.arrayMap(data.password_hints || [], function (hint) {
                return new PasswordHintVM(hint, row);
            }));
            row.hasPar2(!!data.has_par2);
        }).fail(function () {
            row.filesLoaded(true); // don't hammer a failing endpoint
        }).always(function () {
            row.detailLoading(false);
        });
    };

    self.closeDetail = function () {
        var row = self.detailRow();
        if (row) row.detailOpen(false);
        self.detailRow(null);
    };

    self.loadSimilar = function (row) {
        if (!row.isAtimto || row.similarLoaded()) return;
        callAPI({ mode: 'nzbsearch', name: 'similar', filegroup: row.filegroup_id }, 90000).done(function (response) {
            row.similar(ko.utils.arrayMap(response.nzbsearch || [], function (item) {
                return item;
            }));
            row.similarLoaded(true);
        });
    };

    /***
        "Alternative suchen" (Journey C, Teile-Realität): the history offers
        alternatives for a finished Atimto job. With a stored search query,
        re-run that search; a discover grab (no query) shows the release's
        own detail as the anchor, whose "similar" section lists the
        alternatives.
    ***/
    self.openAlternatives = function (filegroupId, query, jobName) {
        jQuery('a[href="#search-tab"]').tab('show');
        if (query) {
            self.searchTerm(query);
            self.runSearch();
            return;
        }
        var row = new SearchResultVM({ filegroup_id: filegroupId, title: jobName || '', kind: 'atimto' }, self);
        self.results([row]);
        self.hasSearched(true);
        self.openDetail(row);
    };

    /***
        Saved passwords (concept E4): one list from keyring + password file
    ***/
    self.loadSavedPasswords = function () {
        if (self.passwordsLoaded()) return;
        self.refreshSavedPasswords();
    };

    self.refreshSavedPasswords = function () {
        callAPI({ mode: 'nzbsearch', name: 'passwords' }, 15000).done(function (response) {
            self.savedPasswords(ko.utils.arrayMap(response.nzbsearch || [], function (entry) {
                return { password: entry.password, source: entry.source };
            }));
            self.passwordsLoaded(true);
        });
    };

    self.deletePassword = function (entry) {
        callAPI({ mode: 'nzbsearch', name: 'passwords', delete: entry.password }, 15000).done(function (response) {
            self.savedPasswords(ko.utils.arrayMap(response.nzbsearch || [], function (item) {
                return { password: item.password, source: item.source };
            }));
        });
    };

    self.togglePasswords = function () {
        self.showPasswords(!self.showPasswords());
        if (self.showPasswords()) self.loadSavedPasswords();
    };

    /***
        Saved searches (journey H): star next to the filters opens the
        panel; saving captures query + filters + the notify switch
    ***/
    self.loadSavedSearches = function () {
        callAPI({ mode: 'nzbsearch', name: 'saved' }, 15000).done(function (response) {
            self.savedSearches(response.nzbsearch || []);
            self.savedSearchesLoaded(true);
        });
    };

    self.toggleSavedSearches = function () {
        self.showSavedSearches(!self.showSavedSearches());
        if (self.showSavedSearches()) self.loadSavedSearches();
    };

    // The save form: title (required, unique), the notify switch, and the
    // honest 400-cap note for broad searches (concept H)
    self.openSaveForm = function (notify) {
        self.saveTitle(self.searchTerm().trim() || glitterTranslate.search.currentlyPopular);
        self.saveNotify(notify !== false);
        self.showSavedSearches(true);
        self.showSaveForm(true);
    };

    self.saveCurrent = function () {
        var title = self.saveTitle().trim();
        if (!title) return;
        callAPI(
            {
                mode: 'nzbsearch',
                name: 'save',
                title: title,
                query: self.searchTerm().trim(),
                media: self.mediaType(),
                min_size: self.minSizeMb(),
                max_age: self.maxAgeDays(),
                hide_erotic: self.hideErotic() ? '1' : '0',
                notify: self.saveNotify() ? '1' : '0',
            },
            15000
        ).done(function (response) {
            self.savedSearches(response.nzbsearch || []);
            self.savedSearchesLoaded(true);
            self.showSaveForm(false);
        });
    };

    self.deleteSaved = function (entry) {
        callAPI({ mode: 'nzbsearch', name: 'delete_saved', title: entry.title }, 15000).done(function (response) {
            self.savedSearches(response.nzbsearch || []);
        });
    };

    self.startRename = function (entry) {
        self.renamingTitle(entry.title);
        self.renewTitle(entry.title);
    };

    self.cancelRename = function () {
        self.renamingTitle('');
    };

    self.commitRename = function (entry) {
        var newTitle = self.renewTitle().trim();
        self.renamingTitle('');
        if (!newTitle || newTitle === entry.title) return;
        callAPI({ mode: 'nzbsearch', name: 'rename_saved', title: entry.title, new_title: newTitle }, 15000).done(function (response) {
            self.savedSearches(response.nzbsearch || []);
        });
    };

    // Opening a saved search applies query + filters and restarts the
    // new-hits counter from the results the user sees (concept H)
    self.openSaved = function (entry) {
        self.searchTerm(entry.query || '');
        self.mediaType(entry.media || '');
        self.minSizeMb(entry.min_size || '');
        self.maxAgeDays(entry.max_age || '');
        self.hideErotic(entry.hide_erotic !== false);
        self.pendingSeenTitle = entry.title;
        self.runSearch();
    };

    self.markSeen = function (title) {
        var ids = [];
        ko.utils.arrayForEach(self.results(), function (row) {
            if (row.filegroup_id !== null) ids.push(row.filegroup_id);
        });
        callAPI({ mode: 'nzbsearch', name: 'seen', title: title, value: ids.join(',') }, 15000).done(function () {
            // Counter restarted; nothing else to do
        });
    };

    // The readiness banner (concept A0) should show before the first search,
    // not only after one - so ask the configured indexers at startup.
    self.loadCapabilities();
}


/**
    One search result row.
**/
function SearchResultVM(data, model) {
    var self = this;
    self.model = model;

    self.title = data.title || '';
    self.url = data.url || '';
    self.baselink = data.baselink || '';
    self.faviconUrl = self.baselink ? '//' + self.baselink + '/favicon.ico' : '';
    self.category = data.category || '';
    self.sizeText = data.size_str || '';
    self.ageText = data.age || '';
    self.ageTs = data.age_ts || 0;
    self.size = data.size || 0;
    self.countFiles = data.count_files || 0;
    self.hasNfo = !!data.has_nfo;
    self.numComments = data.num_comments || 0;
    self.mediaType = data.media_type || 'other';
    self.mediaLabel = glitterTranslate.search.mediaTypes[self.mediaType] || self.mediaType;
    self.erotic = !!data.erotic;
    self.hasPassword = data.password; // tri-state: null unknown, 0 no, 1/2 yes/hinted
    self.indexer = data.indexer || '';
    self.kind = data.kind || 'newznab';
    self.filegroup_id = data.filegroup_id !== null && data.filegroup_id !== undefined ? data.filegroup_id : null;
    self.isAtimto = self.kind === 'atimto' && self.filegroup_id !== null;

    // Grab button: idle -> grabbing -> done | error (concept B, three states)
    self.grabState = ko.observable('idle');
    self.nzoIds = [];
    self.passwordOverride = ko.observable('');

    self.grabLabel = ko.pureComputed(function () {
        var state = self.grabState();
        if (state === 'grabbing') return glitterTranslate.search.grabbing;
        if (state === 'done') return glitterTranslate.search.inQueue;
        if (state === 'error') return glitterTranslate.search.retry;
        if (self.passwordOverride()) return glitterTranslate.search.grabWithPassword;
        return glitterTranslate.search.grab;
    });

    self.grabButtonClass = ko.pureComputed(function () {
        var state = self.grabState();
        if (state === 'done') return 'btn btn-success';
        if (state === 'error') return 'btn btn-danger';
        return 'btn btn-primary';
    });

    self.grabDisabled = ko.pureComputed(function () {
        var state = self.grabState();
        return state === 'grabbing' || state === 'done';
    });

    // "Already grabbed" marking (concept B)
    self.grabbedState = ko.pureComputed(function () {
        self.model.grabbedVersion();
        if (self.filegroup_id === null) return '';
        return self.model.grabbedMap[String(self.filegroup_id)] || '';
    });

    self.grabbedText = ko.pureComputed(function () {
        var state = self.grabbedState();
        if (state === 'queued') return glitterTranslate.search.already;
        if (state === 'history') return glitterTranslate.search.alreadyHistory;
        return '';
    });

    // Space warning before grabbing (concept D, Neon M8)
    self.spaceWarningText = ko.pureComputed(function () {
        var freeMb = self.model.parent.freeSpaceMb();
        if (!freeMb || !self.size || self.size <= freeMb * 1024 * 1024) return '';
        return glitterTranslate.search.spaceWarning
            .replace('%s', self.sizeText)
            .replace('%s', self.model.parent.diskSpaceLeft1() || '');
    });

    /***
        Detail area (concept A6)
    ***/
    self.detailOpen = ko.observable(false);
    self.detailLoading = ko.observable(false);
    self.detailError = ko.observable('');
    self.filesLoaded = ko.observable(false);
    self.hasPar2 = ko.observable(false);
    self.files = ko.observableArray([]);
    self.nfo = ko.observable('');
    self.comments = ko.observableArray([]);
    self.similar = ko.observableArray([]);
    self.similarLoaded = ko.observable(false);
    self.passwordHints = ko.observableArray([]);
    self.showNfo = ko.observable(false);
    self.showComments = ko.observable(false);
    self.showSimilar = ko.observable(false);

    // File-list UX (concept A6, Momentum): name filter over the file list
    self.fileFilter = ko.observable('');
    self.filteredFiles = ko.pureComputed(function () {
        var needle = self.fileFilter().toLowerCase().trim();
        if (!needle) return self.files();
        return ko.utils.arrayFilter(self.files(), function (file) {
            return file.name.toLowerCase().indexOf(needle) !== -1;
        });
    });

    self.toggleDetail = function () {
        if (self.detailOpen()) {
            self.model.closeDetail();
            return;
        }
        self.model.closeDetail(); // one detail panel at a time
        self.detailOpen(true);
        self.model.openDetail(self);
    };

    self.closeDetail = function () {
        self.model.closeDetail();
    };

    self.grab = function () {
        self.model.grab(self);
    };

    self.undoGrab = function () {
        self.model.undoGrab(self);
    };

    // File selection: default all; the grab sends only a real subset
    self.selectedFileIds = ko.pureComputed(function () {
        var ids = [];
        ko.utils.arrayForEach(self.files(), function (file) {
            if (file.selected()) ids.push(file.file_id);
        });
        return ids;
    });

    // PAR2 rule (concept A6): a subset selection loses the repair blocks -
    // say so instead of letting the quick check fail on missing files
    self.showNoRepairHint = ko.pureComputed(function () {
        return self.filesLoaded() && self.selectedFileIds().length < self.files().length && self.hasPar2();
    });

    self.toggleNfo = function () {
        self.showNfo(!self.showNfo());
    };

    self.toggleComments = function () {
        self.showComments(!self.showComments());
    };

    self.toggleSimilar = function () {
        if (!self.showSimilar()) self.model.loadSimilar(self);
        self.showSimilar(!self.showSimilar());
    };

    self.usePasswordHint = function (hint) {
        self.passwordOverride(hint.password);
    };

    self.clearPasswordOverride = function () {
        self.passwordOverride('');
    };

    // Single-file grab from the file list ("Probe laden", concept A6)
    self.grabFile = function (file) {
        self.model.grabSingleFile(self, file);
    };
}


/**
    One file inside a release's detail area.
**/
function DetailFileVM(data, row) {
    var self = this;
    self.row = row;
    self.file_id = data.file_id;
    self.name = data.name || '';
    self.sizeText = data.size_str || '';
    self.parts = data.parts || 0;
    self.complete = data.complete;
    self.isUpload = data.is_upload;
    self.isPar2 = /\.par2$/i.test(self.name);
    // A loose sample file gets its own "load sample" button (concept A6)
    self.isSample = /(^|[^a-z])sample([^a-z]|$)/i.test(self.name);
    self.selected = ko.observable(true); // default: everything

    // Type icon for the file list (concept A6, Momentum-Bestätigung)
    var extension = (self.name.split('.').pop() || '').toLowerCase();
    if (/^(mkv|avi|mp4|mov|wmv|flv|webm|m4v|mpg|mpeg|ts)$/.test(extension)) {
        self.iconClass = 'glyphicon-facetime-video';
    } else if (/^(mp3|flac|ogg|wav|m4a|aac|wma|opus)$/.test(extension)) {
        self.iconClass = 'glyphicon-headphones';
    } else if (/^(zip|rar|7z|tar|gz|bz2)$/.test(extension)) {
        self.iconClass = 'glyphicon-folder-close';
    } else if (/^(pdf|epub|mobi|djvu|txt|fb2)$/.test(extension)) {
        self.iconClass = 'glyphicon-book';
    } else if (/^(jpg|jpeg|png|gif|bmp|svg|webp)$/.test(extension)) {
        self.iconClass = 'glyphicon-picture';
    } else if (/^(nfo|sfv|srr|par2)$/.test(extension)) {
        self.iconClass = 'glyphicon-file';
    } else {
        self.iconClass = 'glyphicon-file';
    }

    // Single click selects this file only (Momentum flow: Einzelklick);
    // the checkboxes stay for multi-selection
    self.selectOnly = function () {
        ko.utils.arrayForEach(self.row.files(), function (file) {
            file.selected(file === self);
        });
    };

    // "Probe laden": this file alone, regardless of the selection
    self.grabFile = function () {
        self.row.grabFile(self);
    };
}


/**
    One comment in a release's detail area.
**/
function DetailCommentVM(data) {
    var self = this;
    self.author = data.author || '';
    self.text = data.text || '';
    self.lang = data.lang || '';
    self.rating = data.rating || 0;
    self.created = data.created || '';
}


/**
    A password candidate found in the release's NFO or comments (concept E3).
**/
function PasswordHintVM(data, row) {
    var self = this;
    self.row = row;
    self.password = data.password || '';
    self.source = data.source || '';
    self.sourceText = self.source === 'nfo' ? 'NFO' : 'Comment';
}