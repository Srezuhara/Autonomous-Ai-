/**
 * Terms, Privacy and Acceptable Use (Phase 35).
 *
 * DRAFTS, written against what this product actually does (bring-your-own
 * Groq key, the public gallery and its remix rule, 30-day retention, the
 * 500 MB quota, email codes, Turnstile, account deletion). They are not legal
 * advice. The operator reviews them and fills in the bracketed values before
 * launch, and `DRAFT` goes false only then. While it is true every page says
 * so at the top.
 *
 * Plain data, rendered as text by `Legal.tsx`: no HTML, no Markdown parser.
 */
export const DRAFT = true;
export const EFFECTIVE = '[effective date]';
export const OPERATOR = '[operator name]';
export const CONTACT = '[contact email]';

export type Section = { heading: string; paragraphs: string[] };
export type LegalDoc = { slug: 'terms' | 'privacy' | 'aup'; title: string; sections: Section[] };

export const TERMS: LegalDoc = {
  slug: 'terms',
  title: 'Terms of Service',
  sections: [
    { heading: 'Who we are', paragraphs: [
      `This service ("Srezix") is run by ${OPERATOR}. By creating an account you agree to these terms and to the Acceptable Use Policy. If you do not agree, do not use the service.`,
    ]},
    { heading: 'What the service does', paragraphs: [
      'You describe an application in plain language. A pipeline of language-model agents plans it, writes the code, and tries to run and test it in an isolated sandbox. You can download the result, refine it, and optionally publish it to the public gallery.',
      'Generated code can be wrong, insecure or incomplete, even when it is marked Verified. Verified means an automated check ran the app and it behaved; it is not a guarantee. Review code before you rely on it, and never deploy it with real users or data without your own review.',
    ]},
    { heading: 'Your account', paragraphs: [
      'You need a verified email address. Keep your password to yourself; you are responsible for what happens under your account. We may suspend an account that breaks these terms or the Acceptable Use Policy.',
    ]},
    { heading: 'Your API key', paragraphs: [
      'Builds run on your own Groq API key. You are responsible for your agreement with Groq and for anything your key is charged. We store the key encrypted and use it only for builds you start.',
    ]},
    { heading: 'Your content and the code you get', paragraphs: [
      'Your prompts and the code generated for you are yours, to the extent anyone can own them. You give us permission to store and process them to run the service: building, verifying, keeping versions, and showing them to you.',
      'Nothing is public unless you publish it. When you publish a project, its prompt, description and code become visible to anyone, and any signed-in user may remix it, which gives them a full copy of the code in their own account to use and change. You can unpublish at any time; copies already remixed stay with the people who made them.',
    ]},
    { heading: 'Limits and retention', paragraphs: [
      'Usage is limited, including builds per hour, builds at once and disk space per account (currently 500 MB). Old versions of a project are deleted after 30 days. The current version of each project, and any published build, is kept. Download anything you want to keep.',
    ]},
    { heading: 'Availability', paragraphs: [
      'The service is provided as it is, while it is available, without warranties of any kind. It is invite-only and may change, pause or end. To the extent the law allows, we are not liable for indirect or consequential loss, lost data or lost profits arising from its use.',
    ]},
    { heading: 'Ending your account', paragraphs: [
      'You can delete your account under Account at any time. That removes your account, your projects and their files. Published projects that others remixed remain in their accounts.',
    ]},
    { heading: 'Changes and contact', paragraphs: [
      `We will post changes here and update the date below. Questions: ${CONTACT}. These terms are governed by the laws of [jurisdiction].`,
    ]},
  ],
};

export const PRIVACY: LegalDoc = {
  slug: 'privacy',
  title: 'Privacy Notice',
  sections: [
    { heading: 'What we collect', paragraphs: [
      'Account: your email address, an optional display name, a password hash (never the password), and when you verified your email.',
      'Your Groq API key, encrypted at rest, plus a short identifier so you can recognise which key is saved.',
      'What you build: prompts, the generated files, build logs, verification results and version history.',
      'Operational data: the IP address of each request, used in memory to enforce rate limits, and server logs used to run and debug the service.',
    ]},
    { heading: 'Who else receives it', paragraphs: [
      'Groq: your prompts and the pipeline’s working text are sent to Groq with your key to generate code. Groq’s own privacy terms apply to what they receive.',
      'Email: sign-up and password-reset codes are sent by email through our mail provider [e.g. Google Gmail].',
      'Cloudflare Turnstile checks that sign-up and password reset come from a person. Cloudflare receives data from your browser to do this.',
      'Hosting: the web app is served by Vercel and the API runs on [hosting provider]. We do not sell personal data or use it for advertising.',
      'Page views: Vercel Web Analytics counts which pages are visited, without cookies. Each page address is sent without its query string, so it never includes your email address.',
    ]},
    { heading: 'Cookies and local storage', paragraphs: [
      'A cookie, set when you sign in, keeps that browser tab signed in until the browser closes. It is limited to the sign-in endpoints and is not used for tracking. There are no analytics or advertising cookies. The app also keeps a random tab identifier in your browser’s session storage, so that each sign-in belongs to one tab; it is deleted when the tab closes. Nothing else is stored in your browser.',
    ]},
    { heading: 'What becomes public', paragraphs: [
      'Only what you publish to the gallery: that project’s prompt, description, code and your display name. Reports about published projects are seen by the operator.',
    ]},
    { heading: 'How long we keep it', paragraphs: [
      'Old versions of projects are deleted after 30 days; the current version and published builds are kept until you delete them or your account. Deleting your account removes your account, projects, files and saved key. Copies in backups remain until those backups are replaced [state the backup rotation period].',
    ]},
    { heading: 'Your rights', paragraphs: [
      `You can see and download your projects, delete any of them, and delete your account yourself under Account. For anything else, including a copy of your data or a correction, write to ${CONTACT}. Depending on where you live you may also be able to complain to a data-protection authority.`,
    ]},
    { heading: 'Contact', paragraphs: [
      `${OPERATOR}, ${CONTACT}.`,
    ]},
  ],
};

export const AUP: LegalDoc = {
  slug: 'aup',
  title: 'Acceptable Use Policy',
  sections: [
    { heading: 'Do not use the service to build or publish', paragraphs: [
      'Malware, credential stealers, phishing pages, or anything meant to break into, overload or spy on systems or people you are not authorised to test.',
      'Anything that impersonates a real person or organisation, or collects payment details or passwords under false pretences.',
      'Content that is illegal where you or we are, that sexualises minors, or that harasses, threatens or doxxes anyone.',
    ]},
    { heading: 'Do not abuse the service itself', paragraphs: [
      'Do not try to escape the build sandbox, reach other users’ projects, or get around rate limits, quotas or the human check. Do not use someone else’s API key without permission. Automated sign-ups are not allowed.',
    ]},
    { heading: 'Publishing', paragraphs: [
      'Publish only what you have the right to share. Remove secrets before publishing: the publish step warns about ones it can find, but it cannot find them all. Anyone can report a published project, and we may unpublish it.',
    ]},
    { heading: 'What happens if this is broken', paragraphs: [
      `We may unpublish projects, stop builds, or suspend accounts, and where the law requires it, report to the authorities. To report abuse, use the report button on a gallery page or write to ${CONTACT}.`,
    ]},
  ],
};

export const LEGAL_DOCS = { terms: TERMS, privacy: PRIVACY, aup: AUP } as const;
