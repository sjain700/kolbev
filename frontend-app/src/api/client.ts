// Defined locally because FastAPI exception handlers in backend/app.py emit ErrorResponse without exposing it in OpenAPI schemas.
export interface FieldError {
  field: string;
  reason: string;
}

interface ErrorResponse {
  error_code: string;
  message: string;
  field_errors?: FieldError[];
}

export type QueryParams = Record<string, string | number | boolean | undefined>;

export interface GetOptions {
  params?: QueryParams;
  signal?: AbortSignal;
  bypassCache?: boolean;
}

export interface PostOptions {
  signal?: AbortSignal;
}

export class ApiError extends Error {
  readonly status: number;
  readonly errorCode: string;
  readonly fieldErrors: FieldError[];

  constructor(
    status: number,
    errorCode: string,
    message: string,
    fieldErrors: FieldError[] = [],
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.errorCode = errorCode;
    this.fieldErrors = fieldErrors;
  }
}

// Store resolved payloads instead of in-flight promises so aborting one caller cannot cancel another.
const getCache = new Map<string, unknown>();

export function buildUrl(path: string, params?: QueryParams): string {
  if (!params) return path;
  if (path.includes('?')) {
    throw new Error('Pass query parameters via options.params for canonical cache keys.');
  }
  const entries = Object.entries(params)
    .filter((entry): entry is [string, string | number | boolean] => entry[1] !== undefined)
    .sort(([a], [b]) => a.localeCompare(b));
  if (entries.length === 0) return path;
  const search = new URLSearchParams(entries.map(([key, value]) => [key, String(value)]));
  return `${path}?${search.toString()}`;
}

export function clearApiCache(prefix?: string): void {
  if (!prefix) {
    getCache.clear();
    return;
  }
  for (const key of getCache.keys()) {
    if (key.startsWith(prefix)) getCache.delete(key);
  }
}

async function toApiError(response: Response): Promise<ApiError> {
  try {
    const body = (await response.json()) as Partial<ErrorResponse>;
    if (body.error_code && body.message) {
      return new ApiError(response.status, body.error_code, body.message, body.field_errors ?? []);
    }
  } catch {
    // Non-JSON responses (for example, proxy 502/504 errors) fall through to statusText.
  }
  return new ApiError(
    response.status,
    'HTTP_ERROR',
    response.statusText || `Request failed (${response.status})`,
  );
}

export async function apiGet<T>(path: string, options: GetOptions = {}): Promise<T> {
  const url = buildUrl(path, options.params);
  if (!options.bypassCache && getCache.has(url)) {
    return getCache.get(url) as T;
  }
  const response = await fetch(url, { signal: options.signal });
  if (!response.ok) throw await toApiError(response);
  const data = (await response.json()) as T;
  getCache.set(url, data);
  return data;
}

export async function apiPost<TResponse, TBody>(
  path: string,
  body: TBody,
  options: PostOptions = {},
): Promise<TResponse> {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: options.signal,
  });
  if (!response.ok) throw await toApiError(response);
  return (await response.json()) as TResponse;
}
