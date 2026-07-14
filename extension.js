// X16 Mad Pascal Debugger -- VSCode glue. No build step, no npm
// dependencies: the debug adapter is Python (tools/dap_adapter.py) and
// everything else is declared in package.json. This file wires the
// adapter factory, a default F5 configuration, and lightweight
// completions for .pas files. Same shape as the sibling Prog8 extension.
const vscode = require('vscode');
const path = require('path');

const KEYWORDS = [
    'program', 'unit', 'library', 'uses', 'interface', 'implementation',
    'begin', 'end', 'var', 'const', 'type', 'procedure', 'function',
    'if', 'then', 'else', 'case', 'of', 'for', 'to', 'downto', 'do',
    'while', 'repeat', 'until', 'with', 'record', 'object', 'array',
    'string', 'and', 'or', 'not', 'xor', 'shl', 'shr', 'div', 'mod',
    'in', 'nil', 'true', 'false', 'exit', 'break', 'continue', 'goto',
    'label', 'asm', 'inline', 'absolute', 'forward', 'external'
];
const TYPES = [
    'byte', 'shortint', 'word', 'smallint', 'integer', 'cardinal',
    'boolean', 'char', 'pchar', 'real', 'single', 'pointer', 'text'
];
// common members of the Mad Pascal / X16 runtime units
const MODULES = {
    system: ['writeln', 'write', 'readln', 'read', 'inc', 'dec', 'abs',
        'sqr', 'sqrt', 'random', 'randomize', 'ord', 'chr', 'pred', 'succ',
        'lo', 'hi', 'swap', 'sizeof', 'length', 'move', 'fillchar',
        'halt', 'assign', 'reset', 'rewrite', 'close', 'val', 'str'],
    crt: ['clrscr', 'gotoxy', 'wherex', 'wherey', 'textcolor',
        'textbackground', 'keypressed', 'readkey', 'delay', 'cursoron',
        'cursoroff'],
    sysutils: ['inttostr', 'strtoint', 'inttohex', 'uppercase',
        'lowercase', 'trim', 'copy', 'pos', 'format'],
    graph: ['initgraph', 'closegraph', 'putpixel', 'getpixel', 'line',
        'rectangle', 'circle', 'setcolor', 'cleardevice', 'bar'],
    x16: ['vpoke', 'vpeek', 'vera_addr', 'set_rom_bank', 'set_ram_bank',
        'joystick_get', 'mouse_get', 'screen_set_mode', 'screen_set_charset']
};

function item(label, kind, detail) {
    const it = new vscode.CompletionItem(label, kind);
    if (detail) it.detail = detail;
    return it;
}

function activate(context) {
    context.subscriptions.push(
        vscode.debug.registerDebugAdapterDescriptorFactory('madpascal', {
            createDebugAdapterDescriptor(session) {
                const python = (session.configuration && session.configuration.python) || 'python';
                const adapter = context.asAbsolutePath(path.join('tools', 'dap_adapter.py'));
                return new vscode.DebugAdapterExecutable(python, [adapter]);
            }
        }),

        // F5 on a .pas file without a launch.json still works
        vscode.debug.registerDebugConfigurationProvider('madpascal', {
            resolveDebugConfiguration(folder, config) {
                if (!config.type && !config.request && !config.name) {
                    const editor = vscode.window.activeTextEditor;
                    if (editor && editor.document.languageId === 'madpascal') {
                        config.type = 'madpascal';
                        config.request = 'launch';
                        config.name = 'Debug Mad Pascal program';
                        config.program = editor.document.fileName;
                        config.stopOnEntry = true;
                        if (folder) config.cwd = folder.uri.fsPath;
                    }
                }
                if (!config.program) {
                    vscode.window.showErrorMessage('madpascal debug: no .pas program to launch');
                    return undefined;
                }
                return config;
            }
        }),

        vscode.languages.registerCompletionItemProvider('madpascal', {
            provideCompletionItems(document, position) {
                const line = document.lineAt(position).text.slice(0, position.character);
                const member = line.match(/([A-Za-z_][A-Za-z0-9_]*)\.$/);
                if (member) {
                    const members = MODULES[member[1].toLowerCase()];
                    if (!members) return undefined;
                    return members.map(m => item(m,
                        vscode.CompletionItemKind.Function,
                        member[1] + '.' + m));
                }
                const out = [];
                KEYWORDS.forEach(k => out.push(item(k, vscode.CompletionItemKind.Keyword)));
                TYPES.forEach(t => out.push(item(t, vscode.CompletionItemKind.Struct, 'Pascal type')));
                Object.values(MODULES).forEach(members =>
                    members.forEach(m => out.push(item(m, vscode.CompletionItemKind.Function, 'runtime'))));
                Object.keys(MODULES).forEach(m =>
                    out.push(item(m, vscode.CompletionItemKind.Module, 'runtime unit')));
                return out;
            }
        }, '.')
    );
}

function deactivate() { }

module.exports = { activate, deactivate };
