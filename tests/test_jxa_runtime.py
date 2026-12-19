from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT_PATH = (
    Path(__file__).parents[1]
    / "src"
    / "upnote_to_apple_notes"
    / "jxa"
    / "import_notes.js"
)


def _run_node_harness(js_body: str) -> dict[str, object]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for JXA runtime harness tests")
    result = subprocess.run(
        [node, "-e", js_body],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"node failed: {result.stderr}\n{result.stdout}"
    return json.loads(result.stdout)


def _mock_harness_prefix() -> str:
    return f"""
const path = require("path");
const fs = require("fs");
const {{ createImporter }} = require({json.dumps(str(SCRIPT_PATH))});

function makeMockEnv(initialFolders, initialFiles, options = {{}}) {{
  let nextId = 100;
  const stats = {{ folderScans: 0, bulkBodyFetches: 0, perNoteBodyFetches: 0, byIdLookups: 0 }};
  const files = Object.assign({{}}, initialFiles || {{}});
  const lines = [];

  function makeNoteObj(data, parentFolder) {{
    const state = {{
      id: data.id || `note-${{++nextId}}`,
      name: data.name || "",
      body: data.body || "",
      creationDate: data.creationDate || new Date("2024-01-01T00:00:00Z"),
      modificationDate: data.modificationDate || new Date("2024-01-01T00:00:00Z"),
      attachments: (data.attachments || []).slice(),
      container: parentFolder,
    }};
    const noteObj = {{
      id: () => state.id,
      name: () => state.name,
      body: () => {{
        stats.perNoteBodyFetches += 1;
        return state.body;
      }},
      creationDate: () => state.creationDate,
      modificationDate: () => state.modificationDate,
      container: () => state.container,
      attachments: () => state.attachments.map((att, idx) => ({{
        id: () => `att-${{state.id}}-${{idx}}`,
        name: () => att,
      }})),
      delete: () => {{
        const idx = state.container._notes.indexOf(noteObj);
        if (idx >= 0) state.container._notes.splice(idx, 1);
      }},
    }};
    Object.defineProperty(noteObj, "name", {{
      get: () => () => state.name,
      set: (val) => {{ state.name = val; }},
    }});
    Object.defineProperty(noteObj, "body", {{
      get: () => () => {{
        stats.perNoteBodyFetches += 1;
        return state.body;
      }},
      set: (val) => {{
        state.body = val;
        const m = String(val).match(/<h1>([^<]+)<\\/h1>/);
        if (m) state.name = m[1];
      }},
    }});
    Object.defineProperty(noteObj, "modificationDate", {{
      get: () => () => state.modificationDate,
      set: (val) => {{ state.modificationDate = val; }},
    }});
    noteObj._state = state;
    return noteObj;
  }}

  function makeFolder(spec, parent) {{
    const folder = {{
      _id: spec.id || `folder-${{++nextId}}`,
      _name: spec.name,
      _notes: [],
      _folders: [],
      _parent: parent,
      id: () => folder._id,
      name: () => folder._name,
      container: () => folder._parent,
    }};
    const notesFn = () => folder._notes.slice();
    notesFn.id = () => folder._notes.map((n) => n.id());
    notesFn.body = () => {{
      stats.bulkBodyFetches += 1;
      return folder._notes.map((n) => n._state.body);
    }};
    folder.notes = notesFn;

    const foldersFn = () => {{
      stats.folderScans += 1;
      return folder._folders.slice();
    }};
    foldersFn.whose = (query) => () => folder._folders.filter((f) => f._name === query.name);
    folder.folders = foldersFn;

    for (const n of spec.notes || []) {{
      folder._notes.push(makeNoteObj(n, folder));
    }}
    for (const sub of spec.folders || []) {{
      folder._folders.push(makeFolder(sub, folder));
    }}
    return folder;
  }}

  const account = {{
    _id: "acc-1",
    _name: options.accountName || "iCloud",
    _folders: [],
    id: () => account._id,
    name: () => account._name,
    defaultFolder: () => account._folders.find((f) => f._name === (options.defaultFolderName || "Notes")) || null,
  }};
  const accFoldersFn = () => account._folders.slice();
  accFoldersFn.whose = (query) => () => account._folders.filter((f) => f._name === query.name);
  account.folders = accFoldersFn;

  function collectAllNotes(f) {{
    let all = f._notes.slice();
    for (const sub of f._folders) all = all.concat(collectAllNotes(sub));
    return all;
  }}
  // Deliberately return ALL notes across all folders & trash, matching real Apple Notes JXA!
  const accNotesFn = () => account._folders.flatMap(collectAllNotes);
  accNotesFn.byId = (targetId) => {{
    stats.byIdLookups += 1;
    return accNotesFn().find((n) => n.id() === targetId) || null;
  }};
  account.notes = accNotesFn;

  for (const fSpec of initialFolders || []) {{
    account._folders.push(makeFolder(fSpec, account));
  }}

  const notesApp = {{
    accounts: () => [account],
    make: ({{ new: kind, at, withProperties, withData }}) => {{
      if (kind === "folder") {{
        const createdFolder = makeFolder({{ name: withProperties.name }}, at);
        at._folders.push(createdFolder);
        return createdFolder;
      }}
      if (kind === "note") {{
        const createdNote = makeNoteObj(withProperties, at);
        at._notes.push(createdNote);
        return createdNote;
      }}
      if (kind === "attachment") {{
        const name = path.basename(String(withData));
        at._state.attachments.push(name);
        // Simulate Apple Notes resetting modificationDate to now when attachment is added!
        at._state.modificationDate = new Date("2099-01-01T00:00:00Z");
        return {{ id: () => "att-new", name: () => name }};
      }}
    }},
    move: (note, {{ to }}) => {{
      const prev = note._state.container;
      const idx = prev._notes.indexOf(note);
      if (idx >= 0) prev._notes.splice(idx, 1);
      to._notes.push(note);
      note._state.container = to;
    }},
  }};

  const env = {{
    notesApp,
    readText: (p) => files[p],
    readBase64: (p) => (files[p] ? Buffer.from(files[p]).toString("base64") : null),
    fileSize: (p) => (files[p] ? Buffer.byteLength(files[p]) : 0),
    pathBasename: (p) => path.basename(p),
    makePath: (p) => p,
    writeLine: (line) => lines.push(JSON.parse(line)),
  }};

  return {{ importer: createImporter(env), account, stats, lines }};
}}
"""


def test_jxa_runtime_ignores_account_notes_duplication_and_trash_folders() -> None:
    harness = _mock_harness_prefix() + """
const { importer, stats } = makeMockEnv([
  {
    id: "f-notes",
    name: "Notes",
    notes: [
      { id: "n-root", name: "Root", body: "<p>hi</p><p>UpNote source: upnote:root</p>" },
      { id: "n-other-1", name: "Unrelated", body: "<p>unrelated</p>" },
      { id: "n-other-2", name: "Unrelated 2", body: "<p>unrelated 2</p>" },
    ],
  },
  { id: "f-work", name: "Work", notes: [{ id: "n-work", name: "Work", body: "<p>w</p><p>UpNote source: upnote:work</p>" }] },
  { id: "f-trash-en", name: "Recently Deleted", notes: [{ id: "n-del1", name: "Del", body: "<p>UpNote source: upnote:work</p>" }] },
  { id: "f-trash-es", name: "Eliminadas recientemente", notes: [{ id: "n-del2", name: "Del", body: "<p>UpNote source: upnote:root</p>" }] },
]);

const out = importer.runPayload({
  operation: "verify",
  account_name: "iCloud",
  markers: ["upnote:root", "upnote:work"],
});
console.log(JSON.stringify({ out, stats }));
"""
    data = _run_node_harness(harness)
    notes = data["out"]["notes"]
    assert len(notes["upnote:root"]) == 1
    assert notes["upnote:root"][0]["folder_path"] == []
    assert notes["upnote:root"][0]["default_folder_name"] == "Notes"
    assert len(notes["upnote:work"]) == 1
    assert notes["upnote:work"][0]["folder_path"] == ["Work"]
    assert data["stats"]["perNoteBodyFetches"] == 0
    assert data["stats"]["bulkBodyFetches"] >= 1


def test_jxa_runtime_uses_direct_id_lookup_and_single_scan_rollback() -> None:
    harness = _mock_harness_prefix() + """
const { importer, stats, account } = makeMockEnv([
  { id: "f-notes", name: "Notes", notes: [] },
  {
    id: "f-work",
    name: "Work",
    notes: [
      { id: "dest-1", name: "N1", body: "<h1>N1</h1><p>one</p><p>UpNote source: upnote:1</p>", modificationDate: new Date("2024-01-02T00:00:00Z") },
      { id: "dest-2", name: "N2", body: "<h1>N2</h1><p>two</p><p>UpNote source: upnote:2</p>", modificationDate: new Date("2024-01-02T00:00:00Z") },
    ],
  },
]);

const rollbackOut = importer.runPayload({
  operation: "rollback",
  account_name: "iCloud",
  notes: [
    { source_id: "1", destination_id: "dest-1", marker: "upnote:1", expected_title: "N1", expected_updated_at: "2024-01-02T00:00:00Z" },
    { source_id: "2", destination_id: "dest-2", marker: "upnote:2", expected_title: "N2", expected_updated_at: "2024-01-02T00:00:00Z" },
  ],
});

console.log(JSON.stringify({
  rollbackOut,
  stats,
  remainingNotes: account.notes().length,
}));
"""
    data = _run_node_harness(harness)
    assert [n["status"] for n in data["rollbackOut"]["notes"]] == ["deleted", "deleted"]
    assert data["remainingNotes"] == 0
    assert data["stats"]["byIdLookups"] == 2
    assert data["stats"]["bulkBodyFetches"] == 0


def test_jxa_runtime_embeds_inline_images_prepends_title_reapplies_date_and_streams() -> None:
    harness = _mock_harness_prefix() + """
const { importer, account, lines } = makeMockEnv(
  [{ id: "f-notes", name: "Notes", notes: [] }],
  {
    "/tmp/note1.html": '<p>Hello <img src="file:///tmp/photo%201.png"></p>',
    "/tmp/photo 1.png": "PNGDATA",
    "/tmp/doc.pdf": "PDFDATA",
  }
);

const res = importer.runPayload({
  account_name: "iCloud",
  stream_jsonl: true,
  notes: [
    {
      source_id: "n1",
      title: "My Heading",
      folder: [],
      html_path: "/tmp/note1.html",
      created_at: "2024-01-01T00:00:00Z",
      updated_at: "2024-01-05T12:00:00Z",
      tags: ["project alpha"],
      marker: "upnote:n1",
      inline_image_paths: ["/tmp/photo 1.png"],
      attachment_paths: ["/tmp/doc.pdf"],
    },
  ],
});

const createdNote = account.defaultFolder()._notes[0];
console.log(JSON.stringify({
  res,
  lines,
  savedBody: createdNote._state.body,
  savedUpdatedAt: createdNote._state.modificationDate.toISOString(),
}));
"""
    data = _run_node_harness(harness)
    assert data["res"]["notes"][0]["status"] == "created"
    assert data["savedUpdatedAt"] == "2024-01-05T12:00:00.000Z"
    assert "<h1>My Heading</h1>" in data["savedBody"]
    assert "data:image/png;base64,UE5HREFUQQ==" in data["savedBody"]
    assert "#project-alpha" in data["savedBody"]
    assert [line["type"] for line in data["lines"]] == ["note_result", "done"]


def test_jxa_runtime_embeds_pdf_attachments_as_base64_object() -> None:
    harness = _mock_harness_prefix() + """
const { importer, account } = makeMockEnv(
  [{ id: "f-notes", name: "Notes", notes: [] }],
  {
    "/tmp/note-pdf.html": '<p>See <a href="file:///tmp/doc.pdf">doc.pdf</a></p>',
    "/tmp/doc.pdf": "PDFDATA",
  }
);

const res = importer.runPayload({
  account_name: "iCloud",
  notes: [
    {
      source_id: "n-pdf",
      title: "PDF Note",
      folder: [],
      html_path: "/tmp/note-pdf.html",
      created_at: "2024-01-01T00:00:00Z",
      updated_at: "2024-01-05T12:00:00Z",
      tags: [],
      marker: "upnote:n-pdf",
      attachment_paths: ["/tmp/doc.pdf"],
    },
  ],
});

const createdNote = account.defaultFolder()._notes[0];
console.log(JSON.stringify({
  res,
  savedBody: createdNote._state.body,
  savedAttachments: createdNote._state.attachments,
}));
"""
    data = _run_node_harness(harness)
    assert data["res"]["notes"][0]["attachment_names"] == ["doc.pdf"]
    assert '<object type="application/pdf" data="data:application/pdf;base64,UERGREFUQQ=="></object>' in data["savedBody"]
    assert data["savedAttachments"] == []


def test_jxa_script_parses_cleanly_with_osacompile() -> None:
    osacompile = shutil.which("osacompile")
    if not osacompile:
        pytest.skip("osacompile is only available on macOS")
    result = subprocess.run(
        [osacompile, "-l", "JavaScript", "-o", "/dev/null", str(SCRIPT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"osacompile failed: {result.stderr}"
