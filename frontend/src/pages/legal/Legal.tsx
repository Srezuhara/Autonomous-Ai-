import { Link } from 'react-router-dom';
import { DRAFT, EFFECTIVE, LEGAL_DOCS } from './documents';
import './Legal.css';

/**
 * /terms, /privacy and /aup (Phase 35). Chromeless like the sign-in pages,
 * because they are read before an account exists. Rendered from plain data as
 * text, so nothing in a document can become markup.
 */
export default function Legal({ doc }: { doc: keyof typeof LEGAL_DOCS }) {
  const d = LEGAL_DOCS[doc];
  return (
    <article className="legal">
      <p className="legal__nav">
        <Link to="/">AppBuilder</Link>
        {' · '}<Link to="/terms">Terms</Link>
        {' · '}<Link to="/privacy">Privacy</Link>
        {' · '}<Link to="/aup">Acceptable use</Link>
      </p>
      {DRAFT && (
        <p className="legal__draft" role="note">
          Draft, pending review. This text has not been reviewed yet and is not
          legal advice.
        </p>
      )}
      <h1>{d.title}</h1>
      <p className="legal__date">Effective {EFFECTIVE}</p>
      {d.sections.map(s => (
        <section key={s.heading}>
          <h2>{s.heading}</h2>
          {s.paragraphs.map((p, i) => <p key={i}>{p}</p>)}
        </section>
      ))}
    </article>
  );
}
