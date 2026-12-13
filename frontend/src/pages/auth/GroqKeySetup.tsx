import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight, ExternalLink, Plus, X } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { useAuth } from '../../auth/useAuth';
import { safeNext } from '../../auth/next';
import { Alert, AuthLayout, PasswordField } from './AuthLayout';
import { GROQ_KEYS_URL, describeKeyError } from './messages';


/** Mirrors `database.MAX_GROQ_KEYS`; the server still decides. */
const MAX_KEYS = 5;

/**
 * Phase 29: the Groq key gate — where a new account lands after verifying its
 * email, and where anyone with no working key is sent.
 *
 * Every account builds on its own Groq keys, so nobody spends anyone else's
 * quota. The page walks a first-timer through getting one: open Groq's key
 * page in a new tab, create and copy a key, paste it here. More than one key
 * may be pasted: builds spend the first and fall back to the next when Groq
 * refuses it or it is out of today's quota. Each key is checked with Groq
 * (a free model list, then one tiny answer per model) before it is saved,
 * encrypted; after that only its last four characters are ever shown.
 *
 *   (default)   add keys after the ones already saved (first time: the first)
 *   ?add=1      the same, for someone who already has a working key (Account)
 *   ?replace=1  replace EVERY saved key with one (a build found none working)
 */
export default function GroqKeySetup() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { status, user, signOut } = useAuth();
  const next = safeNext(params.get('next'));
  const replacing = params.get('replace') === '1';
  const adding = params.get('add') === '1';
  const [keys, setKeys] = useState<string[]>(['']);
  const [errors, setErrors] = useState<(string | null)[]>([null]);
  const [saved, setSaved] = useState<string[]>([]);
  const [outOfQuota, setOutOfQuota] = useState(false);
  const [busy, setBusy] = useState(false);
  // Once a save has happened here, leave only on purpose: saving the first
  // key flips `ready`, and an automatic redirect then would swallow the
  // result of the other keys and any out-of-quota warning.
  const [stay, setStay] = useState(false);

  if (status === 'loading') return <div className="route-fallback" aria-busy />;
  if (status === 'anonymous' || !user) {
    return <Navigate to={`/login?next=${encodeURIComponent('/setup-key')}`} replace />;
  }
  const gate = user.groq_key;
  if (!gate?.required) return <Navigate to={next} replace />;              // an admin: the pool
  if (gate.ready && !replacing && !adding && !stay && !busy) return <Navigate to={next} replace />;

  const multi = !replacing;
  const filled = keys.map(k => k.trim()).filter(Boolean);

  function setKey(i: number, value: string) {
    setKeys(ks => ks.map((k, j) => (j === i ? value : k)));
    setErrors(es => es.map((e, j) => (j === i ? null : e)));
  }
  function addField() {
    setKeys(ks => [...ks, '']);
    setErrors(es => [...es, null]);
  }
  function removeField(i: number) {
    setKeys(ks => ks.filter((_, j) => j !== i));
    setErrors(es => es.filter((_, j) => j !== i));
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setStay(true);
    const left: string[] = [];
    const leftErrors: (string | null)[] = [];
    const nowSaved: string[] = [];
    let quota = false;
    // In order: the order they are typed is the order builds will try them.
    for (const raw of keys) {
      const key = raw.trim();
      if (!key) continue;
      try {
        const out = replacing ? await api.saveGroqKey(key) : await api.addGroqKey(key);
        nowSaved.push(key.slice(-4));
        if (out.warning === 'groq_key_out_of_quota') quota = true;
      } catch (err) {
        left.push(key);
        leftErrors.push(describeKeyError(err instanceof ApiError ? err.code : undefined));
      }
    }
    setBusy(false);
    setSaved(s => [...s, ...nowSaved]);
    if (left.length) {
      setKeys(left);
      setErrors(leftErrors);
      return;
    }
    if (quota) {
      setOutOfQuota(true);
      return;
    }
    navigate(next, { replace: true });
  }

  if (outOfQuota) {
    return (
      <AuthLayout eyebrow="Groq key" title={<>Key <em>saved</em></>}>
        <Alert kind="info">
          Groq says a key you saved is out of quota for today. It refills continuously, at
          about 8,333 tokens an hour per model; a build needs roughly 80–120K.
        </Alert>
        <div className="auth-submit">
          <CTA type="button" onClick={() => navigate(next, { replace: true })} icon={<ArrowRight size={14} />}>
            Continue
          </CTA>
        </div>
      </AuthLayout>
    );
  }

  const title = replacing ? <>Replace your <em>keys</em></>
    : adding ? <>Add a <em>Groq key</em></>
    : <>Add your <em>Groq key</em></>;
  const submitLabel = busy ? 'Checking with Groq…'
    : replacing ? 'Check and replace'
    : adding ? (filled.length > 1 ? 'Check and add keys' : 'Check and add')
    : 'Check and continue';

  return (
    <AuthLayout
      eyebrow="Groq key"
      title={title}
      sub={adding || replacing
        ? 'Builds run on your own Groq account, so your quota is yours alone.'
        : 'Builds run on your own Groq account, so your quota is yours alone. A free key works, and it takes a minute.'}
    >
      <ol className="keysteps">
        <li className="keystep">
          <span className="keystep__n" aria-hidden>1</span>
          <div className="keystep__body">
            <p className="keystep__title">Open Groq’s key page</p>
            <p className="keystep__text">Sign in, or create a free Groq account. It opens in a new tab, so this page stays here.</p>
            <a className="keystep__open" href={GROQ_KEYS_URL} target="_blank" rel="noreferrer"
               aria-label="Open console.groq.com/keys (opens in a new tab)">
              Open console.groq.com/keys <ExternalLink size={13} aria-hidden />
            </a>
          </div>
        </li>
        <li className="keystep">
          <span className="keystep__n" aria-hidden>2</span>
          <div className="keystep__body">
            <p className="keystep__title">Create a key and copy it</p>
            <p className="keystep__text">
              Press <strong>Create API Key</strong>, give it any name, and copy the key. It starts
              with <code>gsk_</code>, and Groq shows it only once.
            </p>
          </div>
        </li>
        <li className="keystep">
          <span className="keystep__n" aria-hidden>3</span>
          <div className="keystep__body">
            <p className="keystep__title">Paste it here</p>
          </div>
        </li>
      </ol>

      <form className="auth-form" onSubmit={onSubmit} noValidate>
        {saved.length > 0 && (
          <Alert kind="success">
            Saved: {saved.map(l => `…${l}`).join(', ')}.
            {keys.length ? ' Fix the key below, or remove it and continue.' : ''}
          </Alert>
        )}
        {keys.map((k, i) => (
          <div className="keyfield" key={i}>
            <PasswordField
              label={i === 0 ? 'Groq API key' : `Groq API key ${i + 1}`}
              name={`groq-key-${i}`} autoComplete="off" spellCheck={false}
              placeholder="gsk_…" required={i === 0} value={k} invalid={!!errors[i]}
              hint={i === 0 && !errors[i]
                ? 'We check it with Groq using a few tokens, then store it encrypted. You will only ever see its last four characters.'
                : undefined}
              onChange={e => setKey(i, e.target.value)}
            />
            {i > 0 && (
              <button type="button" className="keyfield__remove" onClick={() => removeField(i)}
                      aria-label={`Remove key field ${i + 1}`}>
                <X size={14} aria-hidden />
              </button>
            )}
            {errors[i] && <Alert kind="error">{keys.length > 1 ? `Key ${i + 1}: ` : ''}{errors[i]}</Alert>}
          </div>
        ))}

        {multi && keys.length < MAX_KEYS && (
          <div className="keyfield__more">
            <button type="button" className="auth-link" onClick={addField}>
              <Plus size={12} aria-hidden /> Add another key
            </button>
            <p className="field__hint">
              Optional. Builds use your first key and switch to the next if Groq refuses it or it
              runs out of today’s quota. Keys from the same Groq account share one quota, so an
              extra key adds capacity only if it comes from a different Groq account.
            </p>
          </div>
        )}

        <div className="auth-submit">
          <CTA type="submit" disabled={busy || filled.length === 0} icon={<ArrowRight size={14} />}>
            {submitLabel}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        {replacing || adding
          ? <Link className="auth-link" to={next}>{stay && saved.length ? 'Done' : 'Cancel'}</Link>
          : stay && saved.length
            ? <button type="button" className="auth-link" onClick={() => navigate(next, { replace: true })}>Continue without it</button>
            : <Link className="auth-link" to="/account">Account</Link>}
        <button type="button" className="auth-link" onClick={async () => {
          await signOut();
          navigate('/login', { replace: true });
        }}>
          Sign out
        </button>
      </div>
    </AuthLayout>
  );
}
