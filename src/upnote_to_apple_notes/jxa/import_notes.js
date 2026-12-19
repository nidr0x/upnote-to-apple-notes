const SYSTEM_TRASH_NAMES = [
  "recently deleted",
  "eliminadas recientemente",
  "zuletzt gelöscht",
  "suppressions récentes",
  "eliminati di recente",
  "apagadas recentemente",
  "最近削除した項目",
  "最近删除",
];

const MAX_INLINE_IMAGE_BYTES = 20 * 1024 * 1024;

const MIME_BY_EXTENSION = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".webp": "image/webp",
  ".svg": "image/svg+xml",
  ".bmp": "image/bmp",
  ".tif": "image/tiff",
  ".tiff": "image/tiff",
  ".heic": "image/heic",
};

const ATTACHMENT_MIME_BY_EXTENSION = {
  ".pdf": "application/pdf",
  ".csv": "text/csv",
  ".txt": "text/plain",
  ".json": "application/json",
  ".vcf": "text/vcard",
  ".zip": "application/zip",
  ".doc": "application/msword",
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".xls": "application/vnd.ms-excel",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
};

function createImporter(env) {
  const notesApp = env.notesApp;

  function isTrashFolder(folder) {
    try {
      const name = String(folder.name() || "").trim().toLowerCase();
      return SYSTEM_TRASH_NAMES.indexOf(name) !== -1;
    } catch (_err) {
      return false;
    }
  }

  function childFolder(container, name) {
    const matches = container.folders.whose({ name })();
    return matches.length > 0 ? matches[0] : null;
  }

  function getDefaultFolder(account) {
    try {
      if (typeof account.defaultFolder === "function") {
        const candidate = account.defaultFolder();
        if (candidate) {
          return candidate;
        }
      }
    } catch (_err) {
      // Fall back to standard Notes folder or account root.
    }
    const notesFolder = childFolder(account, "Notes");
    return notesFolder || account;
  }

  function getDefaultFolderInfo(account) {
    const folder = getDefaultFolder(account);
    if (!folder || folder === account) {
      return { folder: account, id: null, name: null };
    }
    try {
      return {
        folder,
        id: typeof folder.id === "function" ? String(folder.id()) : null,
        name: typeof folder.name === "function" ? String(folder.name()) : null,
      };
    } catch (_err) {
      return { folder, id: null, name: null };
    }
  }

  function parseRequiredDate(value, fieldName, sourceId) {
    const numeric = typeof value === "number" || (typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value));
    const timestamp = numeric ? Number(value) : value;
    const parsed = new Date(numeric && Math.abs(timestamp) < 100000000000 ? timestamp * 1000 : timestamp);
    if (Number.isNaN(parsed.getTime())) {
      throw new Error(`Invalid ${fieldName} for note ${sourceId}: ${value}`);
    }
    return parsed;
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;");
  }

  function stripHtmlTags(html) {
    return String(html || "")
      .replace(/<[^>]*>/g, " ")
      .replace(/&nbsp;/gi, " ")
      .replace(/&amp;/gi, "&")
      .replace(/&lt;/gi, "<")
      .replace(/&gt;/gi, ">")
      .replace(/&quot;/gi, '"')
      .replace(/\s+/g, " ")
      .trim();
  }

  function normalizedTags(tags) {
    return (Array.isArray(tags) ? tags : [])
      .map((tag) => String(tag).trim().replace(/^#+/, "").replace(/\s+/g, "-"))
      .filter(Boolean)
      .map((tag) => `#${tag}`);
  }

  function extensionOf(filePath) {
    const match = String(filePath || "").match(/(\.[a-zA-Z0-9]+)$/);
    return match ? match[1].toLowerCase() : "";
  }

  function embedInlineImages(html, inlineImagePaths) {
    if (!Array.isArray(inlineImagePaths) || inlineImagePaths.length === 0) {
      return html;
    }
    const allowedByPath = {};
    for (const candidate of inlineImagePaths) {
      allowedByPath[String(candidate)] = true;
    }

    return String(html).replace(
      /(<img\b[^>]*\bsrc=)(["'])(file:\/\/[^"']+)\2/gi,
      function (fullMatch, prefix, quote, fileUrl) {
        let localPath;
        try {
          localPath = decodeURIComponent(fileUrl.replace(/^file:\/\//i, ""));
        } catch (_err) {
          return fullMatch;
        }
        if (!allowedByPath[localPath]) {
          return fullMatch;
        }
        const mime = MIME_BY_EXTENSION[extensionOf(localPath)];
        if (!mime) {
          return fullMatch;
        }
        try {
          if (typeof env.fileSize === "function" && env.fileSize(localPath) > MAX_INLINE_IMAGE_BYTES) {
            return fullMatch;
          }
          const b64 = env.readBase64(localPath);
          if (!b64) {
            return fullMatch;
          }
          return `${prefix}${quote}data:${mime};base64,${b64}${quote}`;
        } catch (_err) {
          return fullMatch;
        }
      }
    );
  }

  function embedInlineAttachments(html, attachmentPaths) {
    if (!Array.isArray(attachmentPaths) || attachmentPaths.length === 0) {
      return { html, remainingAttachmentPaths: [], embeddedAttachmentNames: [] };
    }
    const allowedByPath = {};
    for (const candidate of attachmentPaths) {
      allowedByPath[String(candidate)] = true;
    }
    const embeddedPaths = {};
    const embeddedNames = [];

    function tryEmbedObject(localPath) {
      const mime = ATTACHMENT_MIME_BY_EXTENSION[extensionOf(localPath)] || "application/octet-stream";
      try {
        if (typeof env.fileSize === "function" && env.fileSize(localPath) > MAX_INLINE_IMAGE_BYTES) {
          return null;
        }
        const b64 = env.readBase64(localPath);
        if (!b64) {
          return null;
        }
        embeddedPaths[localPath] = true;
        const name = typeof env.pathBasename === "function" ? env.pathBasename(localPath) : localPath;
        if (embeddedNames.indexOf(name) === -1) {
          embeddedNames.push(name);
        }
        return `<object type="${mime}" data="data:${mime};base64,${b64}"></object>`;
      } catch (_err) {
        return null;
      }
    }

    let updatedHtml = String(html).replace(
      /<a\b[^>]*\bhref=(["'])(file:\/\/[^"']+)\1[^>]*>([\s\S]*?)<\/a>/gi,
      function (fullMatch, _quote, fileUrl, innerHtml) {
        let localPath;
        try {
          localPath = decodeURIComponent(fileUrl.replace(/^file:\/\//i, ""));
        } catch (_err) {
          return fullMatch;
        }
        if (!allowedByPath[localPath]) {
          return fullMatch;
        }
        const objectTag = tryEmbedObject(localPath);
        if (!objectTag) {
          return fullMatch;
        }
        return `${innerHtml}<br>${objectTag}`;
      }
    );

    const remainingAttachmentPaths = [];
    for (const candidate of attachmentPaths) {
      const pathStr = String(candidate);
      if (embeddedPaths[pathStr]) {
        continue;
      }
      const objectTag = tryEmbedObject(pathStr);
      if (objectTag) {
        const label = typeof env.pathBasename === "function" ? env.pathBasename(pathStr) : pathStr;
        updatedHtml += `<p>${escapeHtml(label)}</p>${objectTag}`;
      } else {
        remainingAttachmentPaths.push(candidate);
      }
    }

    return {
      html: updatedHtml,
      remainingAttachmentPaths,
      embeddedAttachmentNames: embeddedNames,
    };
  }

  function bodyWithMetadata(title, body, tags, marker, includeSourceFooter = true) {
    const trimmedTitle = String(title || "").trim();
    const plainBody = stripHtmlTags(body);
    const needsHeading = trimmedTitle.length > 0 && plainBody.indexOf(trimmedTitle) !== 0;
    const heading = needsHeading ? `<h1>${escapeHtml(trimmedTitle)}</h1>` : "";
    const renderedTags = normalizedTags(tags);
    const tagFooter = renderedTags.length > 0
      ? `<p>${renderedTags.map(escapeHtml).join(" ")}</p>`
      : "";
    const sourceFooter = includeSourceFooter === false
      ? ""
      : `<p>UpNote source: ${escapeHtml(marker)}</p>`;
    return `${heading}${body}${tagFooter}${sourceFooter}`;
  }

  function sourceMarker(body) {
    const match = String(body).match(/UpNote source: (upnote:[^<\s]+)/);
    return match ? match[1] : null;
  }

  function collectImportedNotes(
    accountContainer,
    wantedMarkers,
    foundNotes,
    folderPath,
    knownDestinationIds
  ) {
    const defaultInfo = getDefaultFolderInfo(accountContainer);
    const seenNoteIds = {};
    const skipNoteIds = {};
    if (Array.isArray(knownDestinationIds)) {
      for (const knownId of knownDestinationIds) {
        if (knownId) {
          skipNoteIds[String(knownId)] = true;
        }
      }
    }

    function recordMatch(marker, note, currentPath, defaultFolderName, cachedBody) {
      if (!foundNotes[marker]) {
        foundNotes[marker] = [];
      }
      foundNotes[marker].push({
        note,
        folderPath: currentPath,
        defaultFolderName: defaultFolderName || null,
        cachedBody: cachedBody !== undefined ? String(cachedBody) : undefined,
      });
    }

    function walkFolder(folder, currentPath, depth) {
      if (isTrashFolder(folder)) {
        return;
      }
      let folderId = null;
      try {
        if (typeof folder.id === "function") {
          folderId = String(folder.id());
        }
      } catch (_err) {
        folderId = null;
      }
      const isDefaultRoot =
        depth === 0 && defaultInfo.id !== null && folderId === defaultInfo.id;
      const effectivePath = isDefaultRoot ? [] : currentPath;
      const defaultFolderName = isDefaultRoot ? defaultInfo.name : null;

      const notesProxy = folder.notes;
      const notesList = typeof notesProxy === "function" ? notesProxy() : [];
      let bulkIds = null;
      try {
        if (typeof notesProxy.id === "function") {
          bulkIds = notesProxy.id();
        }
      } catch (_err) {
        bulkIds = null;
      }

      if (Array.isArray(bulkIds) && bulkIds.length === notesList.length) {
        const indicesToCheck = [];
        for (let i = 0; i < bulkIds.length; i += 1) {
          const noteId = String(bulkIds[i]);
          if (seenNoteIds[noteId]) {
            continue;
          }
          seenNoteIds[noteId] = true;
          if (skipNoteIds[noteId]) {
            continue;
          }
          indicesToCheck.push(i);
        }
        if (indicesToCheck.length > 0) {
          let bulkBodies = null;
          if (
            indicesToCheck.length === bulkIds.length &&
            typeof notesProxy.body === "function"
          ) {
            try {
              bulkBodies = notesProxy.body();
            } catch (_err) {
              bulkBodies = null;
            }
          }
          if (Array.isArray(bulkBodies) && bulkBodies.length === notesList.length) {
            for (const i of indicesToCheck) {
              const marker = sourceMarker(bulkBodies[i]);
              if (marker && wantedMarkers[marker]) {
                recordMatch(marker, notesList[i], effectivePath, defaultFolderName, bulkBodies[i]);
              }
            }
          } else {
            for (const i of indicesToCheck) {
              const note = notesList[i];
              const bodyText = String(note.body());
              const marker = sourceMarker(bodyText);
              if (marker && wantedMarkers[marker]) {
                recordMatch(marker, note, effectivePath, defaultFolderName, bodyText);
              }
            }
          }
        }
      } else {
        for (const note of notesList) {
          const noteId = String(note.id());
          if (seenNoteIds[noteId]) {
            continue;
          }
          seenNoteIds[noteId] = true;
          if (skipNoteIds[noteId]) {
            continue;
          }
          const bodyText = String(note.body());
          const marker = sourceMarker(bodyText);
          if (marker && wantedMarkers[marker]) {
            recordMatch(marker, note, effectivePath, defaultFolderName, bodyText);
          }
        }
      }

      const subFolders = typeof folder.folders === "function" ? folder.folders() : [];
      for (const subFolder of subFolders) {
        walkFolder(
          subFolder,
          effectivePath.concat([String(subFolder.name())]),
          depth + 1
        );
      }
    }

    const topFolders =
      typeof accountContainer.folders === "function" ? accountContainer.folders() : [];
    for (const folder of topFolders) {
      walkFolder(folder, [String(folder.name())], 0);
    }
  }

  function folderPathForNote(note, account, defaultInfo) {
    try {
      if (typeof note.container !== "function") {
        return null;
      }
      const accountId = typeof account.id === "function" ? String(account.id()) : null;
      const segments = [];
      let current = note.container();
      let guard = 0;
      while (current && guard < 32) {
        guard += 1;
        const currentId = typeof current.id === "function" ? String(current.id()) : null;
        if (accountId && currentId === accountId) {
          break;
        }
        if (isTrashFolder(current)) {
          return { inTrash: true, folderPath: [], defaultFolderName: null };
        }
        const name = typeof current.name === "function" ? String(current.name()) : "";
        let parent = null;
        try {
          parent = typeof current.container === "function" ? current.container() : null;
        } catch (_err) {
          parent = null;
        }
        const parentId =
          parent && typeof parent.id === "function" ? String(parent.id()) : null;
        const isTopLevelDefault =
          defaultInfo.id !== null &&
          currentId === defaultInfo.id &&
          (!parent || (accountId && parentId === accountId));
        if (isTopLevelDefault) {
          return { inTrash: false, folderPath: segments, defaultFolderName: name };
        }
        if (name) {
          segments.unshift(name);
        }
        current = parent;
      }
      return { inTrash: false, folderPath: segments, defaultFolderName: null };
    } catch (_err) {
      return null;
    }
  }

  function findNoteById(account, destinationId, expectedMarker) {
    if (!destinationId) {
      return null;
    }
    try {
      if (!account.notes || typeof account.notes.byId !== "function") {
        return null;
      }
      const candidate = account.notes.byId(String(destinationId));
      if (!candidate) {
        return null;
      }
      const actualId = String(candidate.id());
      if (actualId !== String(destinationId)) {
        return null;
      }
      const defaultInfo = getDefaultFolderInfo(account);
      const pathInfo = folderPathForNote(candidate, account, defaultInfo);
      if (!pathInfo || pathInfo.inTrash) {
        return null;
      }
      if (expectedMarker && sourceMarker(candidate.body()) !== expectedMarker) {
        return null;
      }
      return {
        note: candidate,
        folderPath: pathInfo.folderPath,
        defaultFolderName: pathInfo.defaultFolderName,
      };
    } catch (_err) {
      return null;
    }
  }

  function noteSummary(record) {
    const note = record.note;
    const attachmentsById = {};
    for (const attachment of note.attachments()) {
      attachmentsById[String(attachment.id())] = String(attachment.name());
    }
    return {
      destination_id: String(note.id()),
      title: String(note.name()),
      body: record.cachedBody !== undefined ? record.cachedBody : String(note.body()),
      folder_path: record.folderPath,
      default_folder_name: record.defaultFolderName || null,
      created_at: new Date(note.creationDate()).toISOString(),
      updated_at: new Date(note.modificationDate()).toISOString(),
      attachment_names: Object.values(attachmentsById),
    };
  }

  function ensureAttachments(note, paths) {
    const existingNames = {};
    for (const attachment of note.attachments()) {
      existingNames[String(attachment.name())] = true;
    }
    for (const path of paths || []) {
      const name = env.pathBasename(path);
      if (!existingNames[name]) {
        notesApp.make({ new: "attachment", at: note, withData: env.makePath(path) });
        existingNames[name] = true;
      }
    }
    return Object.keys(existingNames);
  }

  function samePath(left, right) {
    return JSON.stringify(left) === JSON.stringify(right);
  }

  function resolveMarkersWithDirectIds(account, markerItems) {
    const recordsByMarker = {};
    const unresolvedMarkers = {};
    let needsScan = false;

    for (const item of markerItems) {
      const marker = typeof item === "string" ? item : item.marker;
      const destinationId = typeof item === "string" ? null : item.destination_id;
      if (destinationId) {
        const direct = findNoteById(account, destinationId, marker);
        if (direct) {
          recordsByMarker[marker] = [direct];
          continue;
        }
      }
      unresolvedMarkers[marker] = true;
      needsScan = true;
    }

    if (needsScan) {
      const scanned = {};
      collectImportedNotes(account, unresolvedMarkers, scanned, []);
      for (const marker of Object.keys(unresolvedMarkers)) {
        recordsByMarker[marker] = scanned[marker] || [];
      }
    }
    return recordsByMarker;
  }

  function importedNoteRecords(account, markers, destinationIdsByMarker) {
    const markerItems = markers.map((marker) => ({
      marker,
      destination_id: destinationIdsByMarker ? destinationIdsByMarker[marker] : null,
    }));
    const resolved = resolveMarkersWithDirectIds(account, markerItems);
    const summaries = {};
    for (const marker of markers) {
      summaries[marker] = (resolved[marker] || []).map(noteSummary);
    }
    return summaries;
  }

  function ensureFolder(container, name) {
    const existing = childFolder(container, name);
    if (existing) {
      return existing;
    }
    return notesApp.make({
      new: "folder",
      at: container,
      withProperties: { name },
    });
  }

  function resolveContainer(account, folderPath) {
    if (!folderPath || folderPath.length === 0) {
      return getDefaultFolder(account);
    }

    let container = account;
    for (const segment of folderPath) {
      container = ensureFolder(container, segment);
    }
    return container;
  }

  function runPayload(payload) {
    const accounts = notesApp.accounts();
    if (payload.operation === "accounts") {
      return { accounts: accounts.map((candidate) => candidate.name()) };
    }

    const requestedAccountName = payload.account_name;
    const matchingAccounts = requestedAccountName
      ? accounts.filter((account) => account.name() === requestedAccountName)
      : accounts;
    const account = matchingAccounts[0];

    if (!account) {
      const suffix = requestedAccountName ? ` named ${requestedAccountName}` : "";
      throw new Error(`No Apple Notes account is available${suffix}`);
    }
    if (requestedAccountName && matchingAccounts.length > 1) {
      throw new Error(`More than one Apple Notes account is named ${requestedAccountName}`);
    }

    if (payload.operation === "verify") {
      return {
        notes: importedNoteRecords(
          account,
          payload.markers || [],
          payload.destination_ids_by_marker || null
        ),
      };
    }

    if (payload.operation === "rollback") {
      const targets = payload.notes || [];
      const resolved = resolveMarkersWithDirectIds(account, targets);
      const outcomes = targets.map((target) => {
        const matches = resolved[target.marker] || [];
        const record = matches.find(
          (candidate) => String(candidate.note.id()) === String(target.destination_id)
        );
        if (!record) {
          return { source_id: target.source_id, status: "failed", error: "Destination note not found" };
        }
        const match = noteSummary(record);
        if (
          target.expected_title && match.title !== String(target.expected_title)
        ) {
          return { source_id: target.source_id, status: "failed", error: "Destination note was edited after import" };
        }
        if (
          target.expected_updated_at &&
          Math.abs(new Date(match.updated_at).getTime() - new Date(target.expected_updated_at).getTime()) > 5000
        ) {
          return { source_id: target.source_id, status: "failed", error: "Destination note was edited after import" };
        }
        record.note.delete();
        return { source_id: target.source_id, status: "deleted" };
      });
      return { notes: outcomes };
    }

    const notes = payload.notes || [];
    const includeSourceFooter = payload.include_source_footer !== false;
    const existingNotes = {};
    const wantedMarkers = {};
    let needsScan = false;

    for (const note of notes) {
      if (note.destination_id) {
        const direct = findNoteById(account, note.destination_id, note.marker);
        if (direct) {
          existingNotes[note.marker] = [direct];
          continue;
        }
      }
      if (includeSourceFooter) {
        wantedMarkers[note.marker] = true;
        needsScan = true;
      }
    }

    if (needsScan) {
      collectImportedNotes(
        account,
        wantedMarkers,
        existingNotes,
        [],
        payload.known_destination_ids
      );
    }

    const streamJsonl = Boolean(payload.stream_jsonl && typeof env.writeLine === "function");
    const results = notes.map((note) => {
      const folderPath = Array.isArray(note.folder) ? note.folder : [];
      let created = null;
      let outcome;
      try {
        const rawHtml = env.readText(note.html_path);
        const embeddedHtml = embedInlineImages(rawHtml, note.inline_image_paths || []);
        const attachmentEmbed = embedInlineAttachments(embeddedHtml, note.attachment_paths || []);
        const body = bodyWithMetadata(note.title, attachmentEmbed.html, note.tags, note.marker, includeSourceFooter);
        const container = resolveContainer(account, folderPath);
        const creationDate = parseRequiredDate(note.created_at, "created_at", note.source_id);
        const modificationDate = parseRequiredDate(note.updated_at, "updated_at", note.source_id);
        const matches = existingNotes[note.marker] || [];
        if (matches.length > 1) {
          throw new Error(`Duplicate Apple Notes found for ${note.marker}`);
        }
        const existingRecord = matches[0];
        if (existingRecord) {
          const existing = existingRecord.note;
          if (!samePath(existingRecord.folderPath, folderPath)) {
            notesApp.move(existing, { to: container });
          }
          existing.body = body;
          const ensuredNames = ensureAttachments(existing, attachmentEmbed.remainingAttachmentPaths);
          const attachmentNames = attachmentEmbed.embeddedAttachmentNames.concat(ensuredNames);
          let dateWarning = null;
          try {
            existing.modificationDate = modificationDate;
          } catch (dateError) {
            dateWarning = String(dateError);
          }
          outcome = {
            source_id: note.source_id,
            status: "updated",
            marker: note.marker,
            folder_path: folderPath,
            destination_id: String(existing.id()),
            destination_title: String(existing.name()),
            destination_updated_at: new Date(existing.modificationDate()).toISOString(),
            attachment_names: attachmentNames,
          };
          if (dateWarning) {
            outcome.date_warning = dateWarning;
          }
        } else {
          created = notesApp.make({
            new: "note",
            at: container,
            withProperties: { name: note.title, body, creationDate, modificationDate },
          });
          const ensuredNames = ensureAttachments(created, attachmentEmbed.remainingAttachmentPaths);
          const attachmentNames = attachmentEmbed.embeddedAttachmentNames.concat(ensuredNames);
          let dateWarning = null;
          if (ensuredNames.length > 0) {
            try {
              created.modificationDate = modificationDate;
            } catch (dateError) {
              dateWarning = String(dateError);
            }
          }
          outcome = {
            source_id: note.source_id,
            status: "created",
            marker: note.marker,
            folder_path: folderPath,
            destination_id: String(created.id()),
            destination_title: String(created.name()),
            destination_updated_at: new Date(created.modificationDate()).toISOString(),
            attachment_names: attachmentNames,
          };
          if (dateWarning) {
            outcome.date_warning = dateWarning;
          }
        }
      } catch (error) {
        const partialResult = {
          source_id: note.source_id,
          status: "failed",
          marker: note.marker,
          folder_path: folderPath,
          error: String(error),
        };
        if (created) {
          partialResult.destination_id = String(created.id());
          partialResult.created_by_importer = true;
        }
        outcome = partialResult;
      }

      if (streamJsonl) {
        env.writeLine(JSON.stringify({ type: "note_result", note: outcome }));
      }
      return outcome;
    });

    if (streamJsonl) {
      env.writeLine(JSON.stringify({ type: "done" }));
    }
    return { notes: results };
  }

  return {
    runPayload,
    collectImportedNotes,
    bodyWithMetadata,
    embedInlineImages,
    isTrashFolder,
  };
}

function run() {
  ObjC.import("Foundation");

  const notesApp = Application("Notes");
  notesApp.includeStandardAdditions = true;
  const stdin = $.NSFileHandle.fileHandleWithStandardInput;
  const data = stdin.readDataToEndOfFile;
  const payload = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding)));
  const stdoutHandle = $.NSFileHandle.fileHandleWithStandardOutput;
  const fileManager = $.NSFileManager.defaultManager;

  const env = {
    notesApp,
    readText: function (path) {
      const source = $.NSString.stringWithContentsOfFileEncodingError(
        $(path),
        $.NSUTF8StringEncoding,
        null
      );
      if (!source || source.js === undefined) {
        throw new Error(`Unable to read note HTML at ${path}`);
      }
      return source.js;
    },
    readBase64: function (path) {
      const bytes = $.NSData.dataWithContentsOfFile($(path));
      if (!bytes) {
        return null;
      }
      const encoded = bytes.base64EncodedStringWithOptions(0);
      return encoded ? encoded.js : null;
    },
    fileSize: function (path) {
      const attrs = fileManager.attributesOfItemAtPathError($(path), null);
      if (!attrs) {
        return 0;
      }
      return Number(ObjC.unwrap(attrs.objectForKey($.NSFileSize)) || 0);
    },
    pathBasename: function (path) {
      return String($(path).lastPathComponent.js);
    },
    makePath: function (path) {
      return Path(path);
    },
    writeLine: function (line) {
      const text = $.NSString.alloc.initWithUTF8String(`${line}\n`);
      stdoutHandle.writeData(text.dataUsingEncoding($.NSUTF8StringEncoding));
    },
  };

  const importer = createImporter(env);
  const result = importer.runPayload(payload);
  if (payload.stream_jsonl) {
    return;
  }
  return JSON.stringify(result);
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { createImporter };
}
