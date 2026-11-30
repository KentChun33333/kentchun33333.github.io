// One request per worker. Only the SDK in this process handles OAuth credentials.
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createInterface } from 'node:readline/promises';
import { Writable } from 'node:stream';
import { pathToFileURL } from 'node:url';

const PROVIDER = 'openai-codex';
const API = 'openai-codex-responses';
const CODEX_BASE_URL = 'https://chatgpt.com/backend-api';
const DEFAULT_MODEL = 'gpt-6.1-sol';
const SIGN_IN = 'ChatGPT sign-in is required; log in with kentc-agent or Pi (/login → openai-codex).';

class Failure extends Error {
    constructor(kind, message, retryAfter) {
        super(message);
        this.kind = kind;
        this.retryAfter = retryAfter;
    }
}

function send(frame) {
    return new Promise((resolve, reject) => {
        process.stdout.write(`${JSON.stringify(frame)}\n`, (err) => err ? reject(err) : resolve());
    });
}

async function loadSdk(piExecutable) {
    const pi = pathToFileURL(piExecutable).href;
    try {
        // Resolve the published ESM exports relative to the user's real Pi executable,
        // so an npm global installation works without vendoring any JS packages.
        const [agent, ai] = await Promise.all([
            import(import.meta.resolve('@earendil-works/pi-coding-agent', pi)),
            import(import.meta.resolve('@earendil-works/pi-ai', pi)),
        ]);
        if (!agent.ModelRuntime || !agent.getAgentDir || !ai.InMemoryModelsStore ||
            !ai.clampThinkingLevel || !ai.isContextOverflow) {
            throw new Error('Unsupported SDK');
        }
        return { ModelRuntime: agent.ModelRuntime, getAgentDir: agent.getAgentDir, InMemoryModelsStore: ai.InMemoryModelsStore,
            clampThinkingLevel: ai.clampThinkingLevel, isContextOverflow: ai.isContextOverflow };
    } catch {
        throw new Failure('setup', 'Could not load the Pi SDK. Install @earendil-works/pi-coding-agent 0.85.1 or a compatible version on PATH with Node.js >=22.19.');
    }
}

async function readRequest() {
    const chunks = [];
    for await (const chunk of process.stdin) chunks.push(chunk);
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

function modelInfo(model) {
    return { id: model.id, context_window: model.contextWindow, vision: model.input.includes('image') };
}

function contentParts(content, model, allowImages = true) {
    if (content == null) return [];
    if (typeof content === 'string') return [{ type: 'text', text: content }];
    return content.map((part) => {
        if (part.type === 'text') return { type: 'text', text: part.text };
        if (part.type === 'image_url' && allowImages) {
            if (!model.input.includes('image')) {
                throw new Failure('input', 'The selected ChatGPT model does not accept images.');
            }
            const match = /^data:(image\/[a-z0-9.+-]+);base64,([a-z0-9+/=]+)$/i.exec(part.image_url?.url);
            if (!match) throw new Failure('input', 'ChatGPT images must be inline base64 image data URLs.');
            return { type: 'image', mimeType: match[1], data: match[2] };
        }
        throw new Failure('input', 'Unsupported ChatGPT message content type.');
    });
}

function assistantBlocks(message, model, calls) {
    const tools = new Map((message.tool_calls ?? []).map((call) => {
        const name = call.function.name;
        return [call.id, { type: 'toolCall', id: call.id, name, arguments: JSON.parse(call.function.arguments || '{}') }];
    }));
    const replay = message._codex;
    if (!replay) {
        for (const call of tools.values()) calls.set(call.id, call);
        // Other providers' plain reasoning text is not valid Codex reasoning state.
        return [...contentParts(message.content, model, false).filter((part) => part.text), ...tools.values()];
    }
    const content = [];
    let textOffset = 0;
    const text = message.content ?? '';
    const sameModel = replay.model === model.id;
    for (const block of replay.blocks) {
        if (block.type === 'text') {
            const end = textOffset + block.length;
            content.push({ type: 'text', text: text.slice(textOffset, end), textSignature: block.signature });
            textOffset = end;
        } else if (block.type === 'thinking' && sameModel) {
            content.push({ type: 'thinking', thinking: '', thinkingSignature: block.signature, redacted: block.redacted });
        } else if (block.type === 'toolCall') {
            const call = tools.get(block.id);
            if (!call) throw new Failure('input', 'ChatGPT transcript is missing a recorded tool call.');
            // The Agent may have shortened large arguments since the original reply.
            // Always use its current wire arguments, not a second copy of those bytes.
            if (block.itemId) call.id = `${block.id}|${block.itemId}`;
            calls.set(block.id, call);
            call.namespace = block.namespace;
            content.push(call);
            tools.delete(block.id);
        }
    }
    if (textOffset !== text.length || tools.size) {
        throw new Failure('input', 'ChatGPT transcript no longer matches its recorded assistant items.');
    }
    return content;
}

function contextFor(request, model) {
    const instructions = [];
    const messages = [];
    const calls = new Map();
    for (const message of request.messages) {
        switch (message.role) {
            case 'system':
            case 'developer':
                instructions.push(...contentParts(message.content, model, false).map((part) => part.text));
                break;
            case 'user':
                messages.push({ role: 'user', timestamp: 0, content: typeof message.content === 'string'
                    ? message.content : contentParts(message.content, model) });
                break;
            case 'assistant': {
                const content = assistantBlocks(message, model, calls);
                messages.push({ role: 'assistant', timestamp: 0, content,
                    model: message._codex?.model ?? '',
                    provider: message._codex ? PROVIDER : 'openai',
                    api: message._codex ? API : 'openai-completions',
                    stopReason: message.tool_calls?.length ? 'toolUse' : 'stop',
                    usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
                        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
                });
                break;
            }
            case 'tool': {
                const call = calls.get(message.tool_call_id);
                if (!call) throw new Failure('input', 'ChatGPT transcript contains a tool result without its call.');
                messages.push({ role: 'toolResult', timestamp: 0, toolCallId: call.id, toolName: call.name,
                    content: contentParts(message.content, model), isError: message.is_error === true });
                break;
            }
            default:
                throw new Failure('input', 'Unsupported role in ChatGPT transcript.');
        }
    }
    const tools = request.tools?.map(({ type, function: schema }) => {
        if (type !== 'function') throw new Failure('input', 'ChatGPT supports function tools only.');
        return { name: schema.name, description: schema.description ?? '', parameters: schema.parameters };
    });
    return { systemPrompt: instructions.join('\n\n'), messages, tools };
}

function resultFor(reply, endedTools) {
    const finish = { stop: 'stop', toolUse: 'tool_calls', length: 'length' }[reply.stopReason];
    if (!finish) throw new Failure('incomplete', 'ChatGPT did not return a completed stream.');
    const texts = [];
    const thoughts = [];
    const toolCalls = [];
    const blocks = [];
    const callIds = new Set();
    for (const block of reply.content) {
        if (block.type === 'text') {
            texts.push(block.text);
            blocks.push({ type: 'text', length: block.text.length, signature: block.textSignature });
        } else if (block.type === 'thinking') {
            thoughts.push(block.thinking);
            if (block.thinkingSignature) {
                blocks.push({ type: 'thinking', signature: block.thinkingSignature, redacted: block.redacted });
            }
        } else if (block.type === 'toolCall') {
            // Pi's composite includes a Responses item ID; that ID belongs only to
            // Codex replay. Keep the ordinary call ID in the Agent's portable history.
            const [id, itemId] = (block.id ?? '').split('|', 2);
            if (finish !== 'length' && (!block.name || !/^[a-zA-Z0-9_-]{1,64}$/.test(id)
                || !endedTools.has(block.id) || callIds.has(id)
                || !block.arguments || typeof block.arguments !== 'object' || Array.isArray(block.arguments))) {
                throw new Failure('incomplete', 'ChatGPT returned an unfinished or invalid tool call.');
            }
            callIds.add(id);
            toolCalls.push({ id, type: 'function',
                function: { name: block.name, arguments: JSON.stringify(block.arguments) } });
            blocks.push({ type: 'toolCall', id, itemId, namespace: block.namespace });
        }
    }
    const usage = reply.usage;
    return { type: 'result', content: texts.join(''), reasoning: thoughts.join(''), finish, tool_calls: toolCalls,
        usage: usage.totalTokens || usage.input || usage.output || usage.cacheRead || usage.cacheWrite
            ? { prompt_tokens: usage.input + usage.cacheRead + usage.cacheWrite, completion_tokens: usage.output }
            : null,
        replay: { model: reply.model, blocks },
    };
}

function retryDelay(value) {
    if (!value) return undefined;
    if (/^\d+(\.\d+)?$/.test(value)) return Number(value);
    const date = Date.parse(value);
    return Number.isFinite(date) ? Math.max(0, (date - Date.now()) / 1000) : undefined;
}

function streamFailure(reply, response, sdk) {
    const detail = reply.errorMessage ?? '';
    // Do not forward SDK errors, headers, or auth objects. Only emit known categories
    // and token counts parsed from a context overflow diagnostic.
    if (response?.status === 429 || /rate.limit|usage.limit|quota exceeded|too many requests/i.test(detail)) {
        return new Failure('rate_limit', 'ChatGPT subscription rate limit reached.', retryDelay(response?.headers?.['retry-after']));
    }
    if (sdk.isContextOverflow(reply) || /context_length_exceeded/i.test(detail)) {
        const window = /maximum context length(?: is| of|\s*\()?\s*(\d+)/i.exec(detail)?.[1];
        const prompt = /(?:prompt \((\d+) tokens|has (\d+) input tokens|\((\d+) in the messages)/i.exec(detail)?.slice(1).find(Boolean);
        const limit = window ? ` Maximum context length is ${window}.` : '';
        const count = prompt ? ` The request has ${prompt} input tokens.` : '';
        return new Failure('context', `ChatGPT context window exceeded.${limit}${count}`);
    }
    if (response?.status === 401 || /invalid token|failed to extract accountId/i.test(detail)) {
        return new Failure('auth', SIGN_IN);
    }
    if (/model is not supported when using Codex with a ChatGPT account/i.test(detail)) {
        return new Failure('model', 'This model is not available on the signed-in ChatGPT account. Choose another ChatGPT model.');
    }
    if (/before (a terminal response event|response\.completed)|no body|without a stop reason|invalid Codex SSE JSON/i.test(detail)) {
        return new Failure('incomplete', 'ChatGPT stream ended without a valid terminal response.');
    }
    if (reply.stopReason === 'aborted' || /timed out/i.test(detail)) {
        return new Failure('timeout', 'The ChatGPT SDK request was cancelled or timed out.');
    }
    const status = response?.status;
    return new Failure('provider', Number.isInteger(status) && status >= 400
        ? `ChatGPT subscription request failed (HTTP ${status}).`
        : 'ChatGPT subscription request failed.');
}

function reasoningEffort(model, effort, sdk) {
    if (!effort || !model.reasoning) return undefined;
    if (!['none', 'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].includes(effort)) {
        throw new Failure('input', 'Invalid ChatGPT reasoning effort.');
    }
    const clamped = sdk.clampThinkingLevel(model, effort === 'none' ? 'off' : effort);
    return clamped === 'off' ? 'none' : clamped;
}

async function chat(runtime, sdk, model, request, signal, timeoutMs) {
    const context = contextFor(request, model);
    const effort = reasoningEffort(model, request.effort, sdk);
    let auth;
    try {
        auth = await runtime.getAuth(model, { signal });
    } catch {
        if (signal.aborted) throw new Failure('timeout', 'The ChatGPT SDK request timed out.');
        throw new Failure('auth', SIGN_IN);
    }
    if (auth?.source !== 'OAuth' || !auth.auth.apiKey) throw new Failure('auth', SIGN_IN);
    let response;
    const stream = runtime.getProvider(PROVIDER).stream(model, context, {
        apiKey: auth.auth.apiKey, signal, maxTokens: request.max_tokens, reasoningEffort: effort,
        temperature: request.temperature ?? undefined, transport: 'sse', timeoutMs, maxRetries: 0,
        onResponse: (next) => { response = next; },
    });
    const seenTools = new Set();
    const endedTools = new Set();
    for await (const event of stream) {
        if (event.type === 'text_delta' || event.type === 'thinking_delta') {
            if (request.stream_deltas && event.delta) {
                await send({ type: 'delta', kind: event.type === 'text_delta' ? 'content' : 'reasoning', text: event.delta });
            }
        } else if (event.type === 'toolcall_start' || event.type === 'toolcall_end') {
            const tool = event.type === 'toolcall_start' ? event.partial.content[event.contentIndex] : event.toolCall;
            if (event.type === 'toolcall_end') endedTools.add(tool.id);
            if (request.stream_deltas && tool.name && !seenTools.has(event.contentIndex)) {
                seenTools.add(event.contentIndex);
                await send({ type: 'delta', kind: 'tool', text: tool.name });
            }
        } else if (event.type === 'done') {
            return resultFor(event.message, endedTools);
        } else if (event.type === 'error') {
            throw streamFailure(event.error, response, sdk);
        }
    }
    throw new Failure('incomplete', 'ChatGPT stream ended before completion.');
}

async function login(runtime, signal) {
    // Keep interactive OAuth input/output inside Node; the bridge protocol only
    // reports success or failure. Mute terminal echo for pasted redirect codes.
    let silent = false;
    const output = new Writable({ write(chunk, _encoding, callback) {
        if (silent) callback();
        else process.stderr.write(chunk, callback);
    } });
    const terminal = createInterface({ input: process.stdin, output, terminal: true });
    const closed = new AbortController();
    terminal.on('close', () => closed.abort());
    terminal.on('SIGINT', () => closed.abort());
    const loginSignal = AbortSignal.any([signal, closed.signal]);
    try {
        await runtime.login(PROVIDER, 'oauth', {
            signal: loginSignal,
            notify(event) {
                if (event.type === 'auth_url') {
                    process.stderr.write(`Open this URL to sign in to ChatGPT:\n${event.url}\n`);
                } else if (event.type === 'device_code') {
                    process.stderr.write(`Open ${event.verificationUri} and enter code ${event.userCode}.\n`);
                }
            },
            async prompt(prompt) {
                const questionSignal = prompt.signal ? AbortSignal.any([loginSignal, prompt.signal]) : loginSignal;
                if (prompt.type === 'select') {
                    const choices = prompt.options.map((option, index) => `  ${index + 1}. ${option.label}`).join('\n');
                    for (;;) {
                        const value = (await terminal.question(`${prompt.message}\n${choices}\nSelect [1]: `,
                            { signal: questionSignal })).trim();
                        const selected = prompt.options[Number(value || '1') - 1];
                        if (selected) return selected.id;
                    }
                }
                silent = prompt.type === 'manual_code' || prompt.type === 'secret';
                process.stderr.write(`${prompt.message} `);
                try {
                    return await terminal.question('', { signal: questionSignal });
                } finally {
                    silent = false;
                    process.stderr.write('\n');
                }
            },
        });
    } catch {
        throw new Failure('auth', loginSignal.aborted ? 'ChatGPT sign-in was cancelled or timed out.'
            : 'ChatGPT sign-in failed. Try again, or run Pi and use /login → openai-codex.');
    } finally {
        terminal.close();
    }
    return { type: 'result' };
}

async function run(piExecutable, operation, timeoutMs, signal) {
    const sdk = await loadSdk(piExecutable);
    const agentDir = sdk.getAgentDir();
    const authPath = join(agentDir, 'auth.json');
    if (operation !== 'login' && !existsSync(authPath)) throw new Failure('auth', SIGN_IN);
    const modelsStore = new sdk.InMemoryModelsStore();
    if (operation !== 'login') {
        // Restore the official provider's cached catalog without importing Pi's user-configured providers.
        try {
            const data = JSON.parse(await readFile(join(agentDir, 'models-store.json'), { encoding: 'utf8', signal }));
            if (data[PROVIDER]) await modelsStore.write(PROVIDER, data[PROVIDER], { signal });
        } catch (error) {
            if (signal.aborted) throw error;
            if (error.code !== 'ENOENT') {
                throw new Failure('setup', 'Could not read Pi’s model catalog. Run pi update --models and try again.');
            }
        }
    }
    const runtime = await sdk.ModelRuntime.create({ authPath, modelsPath: null, modelsStore, refreshOnCreate: false, signal });
    if (operation === 'login') return login(runtime, signal);
    const provider = runtime.getProvider(PROVIDER);
    const auth = await runtime.checkAuth(PROVIDER, { signal });
    if (provider?.auth.oauth?.isSubscription !== true || auth?.type !== 'oauth') throw new Failure('auth', SIGN_IN);
    await runtime.refresh({ providers: [PROVIDER], allowNetwork: false, signal });
    const models = runtime.getModels(PROVIDER).filter((model) => model.api === API && model.baseUrl === CODEX_BASE_URL);
    if (operation === 'models') return { type: 'result', models: models.map(modelInfo) };
    const request = await readRequest();
    const id = request.model || DEFAULT_MODEL;
    const selected = models.find((entry) => entry.id === id);
    if (!selected) {
        throw new Failure('model', 'The requested ChatGPT model is not in Pi’s catalog. Run pi update --models or select another model.');
    }
    // Catalog request headers are not permitted to override SDK OAuth headers.
    const { headers: _catalogHeaders, ...model } = selected;
    if (operation === 'info') return { type: 'result', model: modelInfo(model) };
    if (operation === 'chat') return chat(runtime, sdk, model, request, signal, timeoutMs);
    throw new Failure('setup', 'Unknown ChatGPT SDK worker operation.');
}

const [, , piExecutable, operation, timeout] = process.argv;
const timeoutMs = Number(timeout);
const controller = new AbortController();
process.once('SIGTERM', () => controller.abort());
process.once('SIGINT', () => controller.abort());
const timer = setTimeout(() => controller.abort(), timeoutMs).unref();
try {
    await send(await run(piExecutable, operation, timeoutMs, controller.signal));
} catch (error) {
    const failure = error instanceof Failure ? error : controller.signal.aborted
        ? new Failure('timeout', 'The ChatGPT SDK worker timed out.')
        : new Failure('worker', 'The ChatGPT SDK worker failed to process this request.');
    await send({ type: 'error', kind: failure.kind, message: failure.message, retry_after: failure.retryAfter });
} finally {
    clearTimeout(timer);
}
