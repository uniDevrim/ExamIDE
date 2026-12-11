import { cp, mkdir } from 'node:fs/promises';
import { resolve } from 'node:path';

const destination = resolve(process.argv[2] || '../frontend_client/vendor');
for (const [name, source] of [
    ['bootstrap', 'bootstrap/dist'],
    ['bootstrap-icons', 'bootstrap-icons/font'],
    ['monaco', 'monaco-editor/min'],
]) {
    const target = resolve(destination, name);
    await mkdir(target, { recursive: true });
    await cp(resolve('node_modules', source), target, { recursive: true });
}
