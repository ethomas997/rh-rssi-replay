// RSSI Replay plugin: database picker, file-name tooltip and seat-table placement for its Run page panel
$(document).ready(function () {
	var PANEL_ID = 'ui-custom-rssi_replay';
	var FILE_FIELD_ID = 'genericBinding_rssi_replay_file';
	var STATUS_FIELD_ID = 'genericBinding_rssi_replay_status';
	var state = { file_name: '', title: '' };
	var dialog_el = null;
	var dialog_body = null;

	var file_input = $('<input type="file" accept=".db,.zip" class="rssi-replay-file-input">').appendTo('body');

	function applyTitle() {
		var field = $('#' + FILE_FIELD_ID);
		if (field.length && state.title && field.attr('title') != state.title) {
			field.attr('title', state.title);
		}
	}

	function placeSeatTable() {
		// keeps the seat table below the panel's fields, so Status is the top item
		var panel_content = $('#' + PANEL_ID).children('.panel-content');
		var form = panel_content.children('ol.form').not('.rssi-replay-status-row');
		var table = panel_content.children('.ui-md-el[data-md-name="rssi_replay_details"]');
		if (form.length && table.length && !table.prev().is(form)) {
			table.insertAfter(form);
		}
	}

	function placeStatusRow() {
		// moves the Status row into its own full-width list above the panel's fields
		var panel_content = $('#' + PANEL_ID).children('.panel-content');
		var form = panel_content.children('ol.form').not('.rssi-replay-status-row');
		var row = form.children('li').has('#' + STATUS_FIELD_ID);
		if (!form.length || !row.length) {
			return;
		}
		var status_list = panel_content.children('ol.rssi-replay-status-row');
		if (!status_list.length) {
			status_list = $('<ol class="form rssi-replay-status-row">');
		}
		status_list.insertBefore(form).append(row);
	}

	new MutationObserver(function () {
		applyTitle();
		placeStatusRow();
		placeSeatTable();
	}).observe(document.body, { childList: true, subtree: true });

	function showNotice(message) {
		var panel_content = $('#' + PANEL_ID).children('.panel-content');
		panel_content.children('.rssi-replay-notice').remove();
		var notice = $('<p class="rssi-replay-notice">').text(message);
		panel_content.prepend(notice);
		setTimeout(function () { notice.fadeOut(400, function () { notice.remove(); }); }, 8000);
	}

	function formatSize(bytes) {
		if (bytes >= 1048576) {
			return (bytes / 1048576).toFixed(1) + ' MB';
		}
		return Math.max(1, Math.round(bytes / 1024)) + ' KB';
	}

	function formatTime(secs) {
		var d = new Date(secs * 1000);
		return d.toLocaleDateString() + ' ' + d.toLocaleTimeString();
	}

	function joinPath(listing, name) {
		var sep = listing.path.endsWith(listing.sep) ? '' : listing.sep;
		return listing.path + sep + name;
	}

	function closeDialog() {
		$.magnificPopup.close();
	}

	function showReading() {
		// shown in the Status field until the server sends the status after reading the database
		$('#' + STATUS_FIELD_ID).text('Reading database...');
	}

	function selectDb(path) {
		showReading();
		socket.emit('rssi_replay_select_db', { path: path });
		closeDialog();
	}

	function listItem(cls, text, on_click) {
		return $('<li>').addClass(cls)
			.append($('<button class="no-style">').text(text))
			.on('click', on_click);
	}

	function renderDir(listing) {
		var content = $('<div>');
		var list = $('<ul class="rssi-replay-list">').appendTo(content);
		listItem('rssi-replay-live', 'Use Server Database', function () { selectDb(null); }).appendTo(list);
		listItem('rssi-replay-browse', 'Browse files', function () {
			file_input.val('');
			file_input.trigger('click');
		}).appendTo(list);

		$('<li class="rssi-replay-path">').text(listing.display_path).appendTo(list);
		if (listing.parent) {
			listItem('rssi-replay-dir rssi-replay-up', '..', function () {
				socket.emit('rssi_replay_list_dir', { path: listing.parent });
			}).appendTo(list);
		}
		$.each(listing.dirs, function (_idx, name) {
			listItem('rssi-replay-dir', name, function () {
				socket.emit('rssi_replay_list_dir', { path: joinPath(listing, name) });
			}).appendTo(list);
		});
		$.each(listing.files, function (_idx, file) {
			var path = joinPath(listing, file.name);
			var item = listItem('rssi-replay-db', file.name, function () { selectDb(path); })
				.append($('<span class="rssi-replay-meta">').text(formatSize(file.size) + ', ' + formatTime(file.mtime)))
				.attr('title', path)
				.appendTo(list);
			if (path == listing.current) {
				item.addClass('current');
			}
		});
		if (!listing.dirs.length && !listing.files.length) {
			$('<li class="rssi-replay-empty">').text('No backups here').appendTo(list);
		}
		if (listing.error) {
			$('<p class="rssi-replay-dialog-error">').text(listing.error).appendTo(content);
		}
		return content;
	}

	function showDir(listing) {
		if (!dialog_el) {
			dialog_el = $('<div class="popup rssi-replay-dialog">');
			$('<h2>').text('Select Database').appendTo(dialog_el);
			var popup_content = $('<div class="popup-content rssi-replay-dialog-content">').appendTo(dialog_el);
			dialog_body = $('<div class="rssi-replay-dialog-body">').appendTo(popup_content);
			$('<div class="control-set rssi-replay-dialog-buttons">')
				.append($('<button class="rssi-replay-cancel">').text('Cancel'))
				.appendTo(popup_content);
		}
		// only the body is replaced, so the popup's own close button stays
		dialog_body.empty().append(renderDir(listing));
		if (!dialog_el.is(':visible')) {
			$.magnificPopup.open({
				items: { src: dialog_el, type: 'inline' }
			});
		}
	}

	// the popup removes the dialog when it closes, dropping handlers bound to its elements, so this one is delegated
	$(document).on('click', '.rssi-replay-cancel', closeDialog);

	$(document).on('click', '.quickbutton', function () {
		if ($(this).data('btn_id') == 'rssi_replay_pick') {
			socket.emit('rssi_replay_list_dir', {});
		}
	});

	file_input.on('change', function () {
		var file = this.files && this.files[0];
		if (!file) {
			return;
		}
		closeDialog();
		showReading();
		var reader = new FileReader();
		reader.onload = function () {
			socket.emit('rssi_replay_upload', { name: file.name, data: reader.result });
		};
		reader.onerror = function () {
			showNotice('Unable to read ' + file.name);
		};
		reader.readAsArrayBuffer(file);
	});

	socket.on('rssi_replay_state', function (msg) {
		state.file_name = msg.file_name;
		state.title = msg.title;
		applyTitle();
	});

	socket.on('rssi_replay_dir', showDir);

	socket.on('rssi_replay_notice', function (msg) {
		showNotice(msg.message);
	});

	socket.on('connect', function () {
		socket.emit('rssi_replay_hello');
	});
	if (socket.connected) {
		socket.emit('rssi_replay_hello');
	}
});
