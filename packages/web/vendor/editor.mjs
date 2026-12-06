// The parts of CodeMirror the JSON rules editor uses, bundled by sync.py as window.CodeMirror.
export { autocompletion } from "@codemirror/autocomplete";
export { json, jsonParseLinter } from "@codemirror/lang-json";
export { syntaxTree } from "@codemirror/language";
export { linter, lintGutter } from "@codemirror/lint";
export { EditorState } from "@codemirror/state";
export { EditorView, keymap } from "@codemirror/view";
export { basicSetup } from "codemirror";
