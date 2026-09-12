import { useId, useState } from 'react';
import type { InputHTMLAttributes, ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { AlertCircle, CheckCircle2, Info, Sparkles } from 'lucide-react';
import { AmbientMesh, Bezel, Eyebrow } from '../../components/ui/primitives';
import './auth.css';

/** The plate every auth screen sits on. */
export function AuthLayout({
  eyebrow, title, sub, children,
}: { eyebrow: string; title: ReactNode; sub?: ReactNode; children: ReactNode }) {
  return (
    <div className="auth-shell">
      <AmbientMesh intensity={0.6} />
      <Link to="/" className="auth-brand" aria-label="AppBuilder home">
        <Sparkles size={14} aria-hidden /> AppBuilder
      </Link>
      <Bezel className="auth-card" featured>
        <header className="auth-head">
          <Eyebrow>{eyebrow}</Eyebrow>
          <h1 className="auth-title">{title}</h1>
          {sub && <p className="auth-sub">{sub}</p>}
        </header>
        {children}
      </Bezel>
    </div>
  );
}

type FieldProps = InputHTMLAttributes<HTMLInputElement> & {
  label: string;
  hint?: string;
  invalid?: boolean;
};

export function Field({ label, hint, invalid, className = '', ...input }: FieldProps) {
  const id = useId();
  const hintId = hint ? `${id}-hint` : undefined;
  return (
    <div className="field">
      <label className="field__label" htmlFor={id}>{label}</label>
      <div className="field__control">
        <input
          id={id}
          className={`field__input ${className}`}
          aria-invalid={invalid || undefined}
          aria-describedby={hintId}
          {...input}
        />
      </div>
      {hint && <p className="field__hint" id={hintId}>{hint}</p>}
    </div>
  );
}

/**
 * A password field with a visible show/hide control. Typing a new password
 * blind on a phone is how people lock themselves out; the toggle is a real
 * button, reachable by keyboard, and says what it will do.
 */
export function PasswordField({ label, hint, invalid, ...input }: FieldProps) {
  const id = useId();
  const [shown, setShown] = useState(false);
  const hintId = hint ? `${id}-hint` : undefined;
  return (
    <div className="field">
      <label className="field__label" htmlFor={id}>{label}</label>
      <div className="field__control">
        <input
          id={id}
          type={shown ? 'text' : 'password'}
          className="field__input field__input--with-toggle"
          aria-invalid={invalid || undefined}
          aria-describedby={hintId}
          {...input}
        />
        <button
          type="button"
          className="field__toggle"
          onClick={() => setShown(s => !s)}
          aria-controls={id}
          aria-pressed={shown}
        >
          {shown ? 'Hide' : 'Show'}
        </button>
      </div>
      {hint && <p className="field__hint" id={hintId}>{hint}</p>}
    </div>
  );
}

/** Errors are announced (role=alert); confirmations politely (role=status). */
export function Alert({ kind, children }: { kind: 'error' | 'info' | 'success'; children: ReactNode }) {
  const Icon = kind === 'error' ? AlertCircle : kind === 'success' ? CheckCircle2 : Info;
  return (
    <p className={`auth-alert auth-alert--${kind}`} role={kind === 'error' ? 'alert' : 'status'}>
      <Icon size={16} aria-hidden />
      <span>{children}</span>
    </p>
  );
}

