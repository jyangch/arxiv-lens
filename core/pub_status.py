"""Infer and canonicalize publication status from arXiv metadata."""

import re

# Institutional report/preprint numbers mistakenly stored in arXiv journal_ref
# (arXiv abs pages share <td class="tablecell jref"> for Report number and Journal ref).
_REPORT_PREFIX_RE = re.compile(
    r'^(?:'
    r'preprint[- ]?no\.?\s*[:#]|'
    r'report[- ]?no\.?\s*[:#]|'
    r'ligo(?:[- ]p\d+|[- ]document\b|\s+p\d+)|'
    r'vir[- ]\d|'
    r'fermilab[- ]|'
    r'riken[- ]|'
    r'slac[- ]pub|'
    r'desy[- ]\d|'
    r'cern[- ]|'
    r'la[- ]ur[- ]|'
    r'ippp/|'
    r'mpp[- ]\d|'
    r'nordita[- ]|'
    r'cquest[- ]|'
    r'ift[- ]|'
    r'inr[- ]th|'
    r'hu[- ]ep[- ]|'
    r'kek[- ]|'
    r'uuitp[- ]|'
    r'iparcos[- ]|'
    r'cetup\b|'
    r'iop/bbsr/|'
    r'nu[- ]qg[- ]|'
    r'pkmu[- ]|'
    r'mcnet[- ]|'
    r'lapth[- ]|'
    r'yitp[- ]|'
    r'kias[- ]|'
    r'ipmu[- ]?\d|'
    r'ttk[- ]\d|'
    r'mit[- ]ctp|'
    r'calt[- ]|'
    r'outp[- ]|'
    r'damtp[- ]|'
    r'tum[- ]hep|'
    r'icrr[- ]|'
    r'resceu[- ]|'
    r'kuns[- ]|'
    r'apctp[- ]'
    r')',
    re.IGNORECASE,
)

# Generic compact alphanumeric report codes like "ABC-DEF-26-001" or "XYZ/26/92".
_GENERIC_REPORT_CODE_RE = re.compile(r'^(?:[A-Z][A-Za-z0-9]*(?:[-/][A-Za-z0-9]+)+(?:\s*,\s*)?)+$')

# Unambiguous canonical journal patterns ordered most-specific first.
_JOURNAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # AAS journals (Letters and Supplements before main ApJ)
    (
        re.compile(
            r'\b(?:the\s+)?astrophysical\s+journal\s+letters?\b'
            r'|\bastrophys\.?\s*j\.?\s*lett\.?(?=\s|$|[,;:\d(])'
            r'|\bapj\s+letters?\b'
            r'|\bapjl\b',
            re.IGNORECASE,
        ),
        'ApJL',
    ),
    (
        re.compile(
            r'\b(?:the\s+)?astrophysical\s+journal\s+supplements?(?:\s+series)?\b'
            r'|\bastrophys\.?\s*j\.?\s*suppl\.?(?=\s|$|[,;:\d(])'
            r'|\bapj\s+supplements?(?:\s+series)?\b'
            r'|\bapjs\b',
            re.IGNORECASE,
        ),
        'ApJS',
    ),
    (
        re.compile(
            r'\b(?:the\s+)?astrophysical\s+journal\b'
            r'|\bastrophys\.?\s*j\.?(?=\s|$|[,;:\d(])'
            r'|\bapj\b',
            re.IGNORECASE,
        ),
        'ApJ',
    ),
    (
        re.compile(
            r'\bresearch\s+notes\s+of\s+the\s+(?:american\s+astronomical\s+society|aas)\b'
            r'|\bres\.?\s*notes\s+aas\b'
            r'|\brnaas\b',
            re.IGNORECASE,
        ),
        'RNAAS',
    ),
    (
        re.compile(
            r'\b(?:the\s+)?astronomical\s+journal\b|\bastron\.?\s*j\.?(?=\s|$|[,;:\d(])',
            re.IGNORECASE,
        ),
        'AJ',
    ),
    (re.compile(r'\bAJ\b'), 'AJ'),
    (re.compile(r'\baas\s+journals?\b', re.IGNORECASE), 'AAS Journals'),
    # Journals containing "Astronomy and Astrophysics" as a substring MUST precede A&A.
    (
        re.compile(
            r'\bresearch\s+in\s+astronomy\s+and\s+astrophysics\b'
            r'|\bres\.?\s*astron\.?\s*astrophys\.?(?=\s|$|[,;:\d(])',
            re.IGNORECASE,
        ),
        'RAA',
    ),
    (re.compile(r'\bRAA\b'), 'RAA'),
    (
        re.compile(
            r'\bannual\s+review\s+of\s+astronomy\s+and\s+astrophysics\b|\bara&a\b',
            re.IGNORECASE,
        ),
        'ARA&A',
    ),
    # A&A family
    (
        re.compile(
            r'\b(?:the\s+)?astronomy\s*(?:&|and)\s*astrophysics\s+reviews?\b'
            r'|\ba&arv\b',
            re.IGNORECASE,
        ),
        'A&ARv',
    ),
    (
        re.compile(
            r'\bastronomy\s*(?:&|and)\s*astrophysics\s+letters?\b'
            r'|\bastron\.?\s*astrophys\.?\s*lett\.?(?=\s|$|[,;:\d(])'
            r'|\ba&a\s+letters?\b'
            r'|\ba&al\b',
            re.IGNORECASE,
        ),
        'A&A Letters',
    ),
    (
        re.compile(
            r'\bastronomy\s*(?:&|and)\s*astrophysics(?:\s+journal)?\b'
            r'|\bastron\.?\s*astrophys\.?(?=\s|$|[,;:\d(])'
            r'|\ba&a\b',
            re.IGNORECASE,
        ),
        'A&A',
    ),
    # RAS / MNRAS family
    (
        re.compile(
            r'\bmonthly\s+notices\s+of\s+(?:the\s+)?royal\s+astronomical\s+society\s+letters?\b'
            r'|\bmnras\s+letters?\b'
            r'|\bmnrasl\b',
            re.IGNORECASE,
        ),
        'MNRAS Letters',
    ),
    (
        re.compile(
            r'\bmonthly\s+notices\s+of\s+(?:the\s+)?royal\s+astronomical\s+society\b'
            r'|\bmon\.?\s*not\.?\s*r\.?\s*astron\.?\s*soc\.?(?=\s|$|[,;:\d(])'
            r'|\bmnras\b',
            re.IGNORECASE,
        ),
        'MNRAS',
    ),
    (
        re.compile(
            r'\b(?:ras|royal\s+astronom(?:y|ical)\s+society)\s+techniques\s+and\s+instruments\b'
            r'|\brasti\b',
            re.IGNORECASE,
        ),
        'RASTI',
    ),
    # Regional astronomical society & astrophysics journals
    (
        re.compile(
            r'\bpublications\s+of\s+the\s+astronomical\s+society\s+of\s+japan\b|\bpasj\b',
            re.IGNORECASE,
        ),
        'PASJ',
    ),
    (
        re.compile(
            r'\bpublications\s+of\s+the\s+astronomical\s+society\s+of\s+the\s+pacific\b|\bpasp\b',
            re.IGNORECASE,
        ),
        'PASP',
    ),
    (
        re.compile(
            r'\bpublications\s+of\s+the\s+astronomical\s+society\s+of\s+australia\b|\bpasa\b',
            re.IGNORECASE,
        ),
        'PASA',
    ),
    (
        re.compile(
            r'\bjournal\s+(?:of|for)\s+high[- ]energy\s+astrophysics\b|\bjheap\b',
            re.IGNORECASE,
        ),
        'JHEAp',
    ),
    (
        re.compile(r'\bprogress\s+in\s+high[- ]energy\s+astrophysics\b|\bphea\b', re.IGNORECASE),
        'PHEA',
    ),
    (
        re.compile(
            r'\bscience\s+china[- ]+physics,?\s*mechanics\s*(?:,|&|and)\s*(?:and\s+)?astronomy\b'
            r'|\bsci\.?\s*china[- ]+phys\.?\s*mech\.?\s*astron\.?'
            r'|\bscience\s+china\s+physics\b'
            r'|\bscpma\b',
            re.IGNORECASE,
        ),
        'SCPMA',
    ),
    (
        re.compile(
            r'\b(?:the\s+)?open\s+journal\s+of\s+astroph(?:ys|sy)ics\b|\boja[p]?\b|\boajp\b',
            re.IGNORECASE,
        ),
        'OJA',
    ),
    (
        re.compile(
            r'\bannual\s+review\s+of\s+nuclear\s+and\s+particle\s+science\b|\barnps\b',
            re.IGNORECASE,
        ),
        'ARNPS',
    ),
    (
        re.compile(r'\bspace\s+science\s+reviews\b|\bssrv\b', re.IGNORECASE),
        'SSRv',
    ),
    (
        re.compile(r'\bliving\s+reviews\s+in\s+relativity\b|\blrr\b', re.IGNORECASE),
        'Living Rev. Relativ.',
    ),
    (
        re.compile(r'\bnew\s+astronomy\s+reviews?\b', re.IGNORECASE),
        'New Astron. Rev.',
    ),
    (
        re.compile(r'\bnew\s+astronomy\b', re.IGNORECASE),
        'New Astron.',
    ),
    (
        re.compile(
            r'\bastronomy\s+(?:&|and)\s+computing\b|\bastron\.?\s*comput\.?(?=\s|$|[,;:\d(])',
            re.IGNORECASE,
        ),
        'Astron. Comput.',
    ),
    (
        re.compile(r'\bastronomy\s+communications\b', re.IGNORECASE),
        'Astronomy Communications',
    ),
    (
        re.compile(
            r'\bastronomy\s+letters\b|\bastron\.?\s*lett\.?(?=\s|$|[,;:\d(])', re.IGNORECASE
        ),
        'Astronomy Letters',
    ),
    (
        re.compile(r'\bastronomy\s+reports\b|\bastron\.?\s*rep\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Astronomy Reports',
    ),
    (
        re.compile(r'\bastrophysical\s+bulletin\b', re.IGNORECASE),
        'Astrophys. Bull.',
    ),
    (
        re.compile(
            r'\bastrophysics\s*(?:&|and)\s*space\s+(?:science|physics)\b|\bap&ss\b',
            re.IGNORECASE,
        ),
        'Ap&SS',
    ),
    (
        re.compile(
            r'\badvances\s+in\s+space\s+research\b|\badv\.?\s*space\s+res\.?', re.IGNORECASE
        ),
        'Adv. Space Res.',
    ),
    (
        re.compile(r'\bjournal\s+of\s+astrophysics\s+and\s+astronomy\b|\bjapa\b', re.IGNORECASE),
        'JApA',
    ),
    (
        re.compile(
            r'\bjournal\s+of\s+astronomical\s+telescopes(?:,\s*instruments(?:,\s*and\s+systems)?)?\b|\bjatis\b',
            re.IGNORECASE,
        ),
        'JATIS',
    ),
    (
        re.compile(r'\bjournal\s+of\s+open\s+source\s+software\b|\bjoss\b', re.IGNORECASE),
        'JOSS',
    ),
    (
        re.compile(r'\bexperimental\s+astronomy\b|\bexp\.?\s*astron\.?', re.IGNORECASE),
        'Exp. Astron.',
    ),
    (
        re.compile(
            r'\brevista\s+mexicana\s+de\s+astronom[ií]a\s+y\s+astrof[ií]sica\b|\brmxaa\b',
            re.IGNORECASE,
        ),
        'RMxAA',
    ),
    (
        re.compile(r'\bacta\s+astronomica\b|\bacta\s+astron\.?', re.IGNORECASE),
        'Acta Astron.',
    ),
    # Nature & Science families (sub-journals before bare Nature/Science)
    (
        re.compile(r'\bnature\s+astronomy\b|\bnat\.?\s*astron\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Nature Astronomy',
    ),
    (
        re.compile(r'\bnature\s+physics\b|\bnat\.?\s*phys\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Nature Physics',
    ),
    (
        re.compile(
            r'\bnature\s+communications\b|\bnat\.?\s*com(?:mun)?\.?(?=\s|$|[,;:\d(])', re.IGNORECASE
        ),
        'Nature Communications',
    ),
    (
        re.compile(r'\bnature\s+reviews\s+physics\b', re.IGNORECASE),
        'Nature Reviews Physics',
    ),
    (
        re.compile(
            r'\bcommunications\s+physics\b|\bcommun\.?\s*phys\.?(?=\s|$|[,;:\d(])', re.IGNORECASE
        ),
        'Commun. Phys.',
    ),
    (
        re.compile(r'\bscientific\s+reports\b|\bsci\.?\s*rep\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Sci. Rep.',
    ),
    (
        re.compile(r'\bscience\s+advances\b|\bsci\.?\s*adv\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Science Advances',
    ),
    (
        re.compile(r'\bscience\s+bulletin\b|\bsci\.?\s*bull\.?(?=\s|$|[,;:\d(])', re.IGNORECASE),
        'Science Bulletin',
    ),
    # APS / Physics / HEP / Gravity journals
    (
        re.compile(
            r'\bphysical\s+review\s+letters?\b|\bphys\.?\s*rev\.?\s*lett(?:ers?)?\.?(?=\s|$|[,;:\d(])',
            re.IGNORECASE,
        ),
        'PRL',
    ),
    (re.compile(r'\bPRL\b'), 'PRL'),
    (
        re.compile(
            r'\bphysical\s+review\s+research\b|\bphys\.?\s*rev\.?\s*research\b',
            re.IGNORECASE,
        ),
        'PRR',
    ),
    (re.compile(r'\bPRR\b'), 'PRR'),
    (
        re.compile(
            r'\bphysical\s+review\s+d\b|\bphys\.?\s*rev\.?\s*d\b',
            re.IGNORECASE,
        ),
        'PRD',
    ),
    (re.compile(r'\bPRD\b'), 'PRD'),
    (
        re.compile(
            r'\bphysical\s+review\s+c\b|\bphys\.?\s*rev\.?\s*c\b',
            re.IGNORECASE,
        ),
        'PRC',
    ),
    (re.compile(r'\bPRC\b'), 'PRC'),
    (
        re.compile(
            r'\bphysical\s+review\s+b\b|\bphys\.?\s*rev\.?\s*b\b',
            re.IGNORECASE,
        ),
        'PRB',
    ),
    (re.compile(r'\bPRB\b'), 'PRB'),
    (
        re.compile(
            r'\bphysical\s+review\s+a\b|\bphys\.?\s*rev\.?\s*a\b',
            re.IGNORECASE,
        ),
        'PRA',
    ),
    (re.compile(r'\bPRA\b'), 'PRA'),
    (
        re.compile(
            r'\bphysical\s+review\s+e\b|\bphys\.?\s*rev\.?\s*e\b',
            re.IGNORECASE,
        ),
        'PRE',
    ),
    (re.compile(r'\bPRE\b'), 'PRE'),
    (
        re.compile(
            r'\bphysical\s+review\s+x\b|\bphys\.?\s*rev\.?\s*x\b',
            re.IGNORECASE,
        ),
        'PRX',
    ),
    (re.compile(r'\bPRX\b'), 'PRX'),
    (
        re.compile(
            r'\breviews\s+of\s+modern\s+physics\b|\brev\.?\s*mod\.?\s*phys\.?(?=\s|$|[,;:\d(])',
            re.IGNORECASE,
        ),
        'RMP',
    ),
    (re.compile(r'\bRMP\b'), 'RMP'),
    (
        re.compile(r'\baps\s+open\s+sci\.?', re.IGNORECASE),
        'APS Open Sci.',
    ),
    (
        re.compile(
            r'\bjournal\s+of\s+cosmology\s+and\s+astroparticle\s+physics\b|\bjcap\b',
            re.IGNORECASE,
        ),
        'JCAP',
    ),
    (
        re.compile(r'\bjournal\s+of\s+high\s+energy\s+physics\b|\bjhep\b', re.IGNORECASE),
        'JHEP',
    ),
    (
        re.compile(r'\bphysics\s+letters\s+b\b|\bphys\.?\s*lett\.?\s*b\b', re.IGNORECASE),
        'PLB',
    ),
    (re.compile(r'\bPLB\b'), 'PLB'),
    (
        re.compile(r'\bnuclear\s+physics\s+b\b|\bnucl\.?\s*phys\.?\s*b\b', re.IGNORECASE),
        'Nucl. Phys. B',
    ),
    (
        re.compile(r'\bnuclear\s+physics\s+a\b|\bnucl\.?\s*phys\.?\s*a\b', re.IGNORECASE),
        'Nucl. Phys. A',
    ),
    (
        re.compile(r'\bastroparticle\s+physics\b|\bastropart\.?\s*phys\.?', re.IGNORECASE),
        'Astropart. Phys.',
    ),
    (
        re.compile(r'\bphysics\s+of\s+the\s+dark\s+universe\b', re.IGNORECASE),
        'Phys. Dark Univ.',
    ),
    (
        re.compile(
            r'\bclassical\s+and\s+quantum\s+gravity\b|\bclass\.?\s*quantum\s+grav\.?',
            re.IGNORECASE,
        ),
        'CQG',
    ),
    (re.compile(r'\bCQG\b'), 'CQG'),
    (
        re.compile(r'\bgeneral\s+relativity\s+and\s+gravitation\b', re.IGNORECASE),
        'GRG',
    ),
    (re.compile(r'\bGRG\b'), 'GRG'),
    (
        re.compile(
            r'\b(?:the\s+)?european\s+physical\s+journal\s+c\b|\beur\.?\s*phys\.?\s*j\.?\s*c\b|\bepjc\b',
            re.IGNORECASE,
        ),
        'EPJC',
    ),
    (
        re.compile(
            r'\b(?:the\s+)?european\s+physical\s+journal\s+plus\b|\beur\.?\s*phys\.?\s*j\.?\s*plus\b',
            re.IGNORECASE,
        ),
        'EPJ Plus',
    ),
    (
        re.compile(r'\bepj\s+web\s+of\s+conferences\b', re.IGNORECASE),
        'EPJ Web Conf.',
    ),
    (
        re.compile(r'\bchinese\s+physics\s+c\b|\bchin\.?\s*phys\.?\s*c\b', re.IGNORECASE),
        'Chin. Phys. C',
    ),
    (
        re.compile(r'\bchinese\s+physics\s+letters\b|\bchin\.?\s*phys\.?\s*lett\.?', re.IGNORECASE),
        'Chin. Phys. Lett.',
    ),
    (
        re.compile(r'\bphysics\s+of\s+plasmas\b|\bphys\.?\s*plasmas\b', re.IGNORECASE),
        'Phys. Plasmas',
    ),
    (
        re.compile(
            r'\bjournal\s+of\s+plasma\s+physics\b|\bj\.?\s*plasma\s+phys\.?',
            re.IGNORECASE,
        ),
        'J. Plasma Phys.',
    ),
    (re.compile(r'\bJPP\b'), 'J. Plasma Phys.'),
    (
        re.compile(r'\bphysics[- ]uspekhi\b|\bphys\.?\s*usp\.?', re.IGNORECASE),
        'Phys. Usp.',
    ),
    (
        re.compile(r'\bfrontiers\s+in\s+astronomy\s+and\s+space\s+sciences\b', re.IGNORECASE),
        'Front. Astron. Space Sci.',
    ),
    (
        re.compile(r'\bjournal\s+of\s+instrumentation\b|\bjinst\b', re.IGNORECASE),
        'JINST',
    ),
    (
        re.compile(
            r'\bnuclear\s+instruments\s+and\s+methods\s+in\s+physics\s+research\s+a\b|\bnima\b',
            re.IGNORECASE,
        ),
        'NIM A',
    ),
    (
        re.compile(r'\breports\s+on\s+progress\s+in\s+physics\b', re.IGNORECASE),
        'Rep. Prog. Phys.',
    ),
    (
        re.compile(r'\bannalen\s+der\s+physik\b', re.IGNORECASE),
        'Ann. Phys.',
    ),
    (
        re.compile(r'\bphysica\s+scripta\b', re.IGNORECASE),
        'Phys. Scr.',
    ),
    (
        re.compile(r'\bspace\s+weather\b', re.IGNORECASE),
        'Space Weather',
    ),
    (
        re.compile(r'\b(?:eso|the)\s+messenger\b', re.IGNORECASE),
        'ESO Messenger',
    ),
    (
        re.compile(r'\bproceedings\s+of\s+science\b', re.IGNORECASE),
        'PoS',
    ),
    (
        re.compile(r'\bPoS\s*\(|\bPoS(?:--|-)[\w-]+|\bPoS\s+[A-Za-z]'),
        'PoS',
    ),
    (
        re.compile(
            r'\b(?:neurips|nips)\b|\badvances\s+in\s+neural\s+information\s+processing\b',
            re.IGNORECASE,
        ),
        'NeurIPS',
    ),
    (
        re.compile(
            r'\biclr\b|\binternational\s+conference\s+on\s+learning\s+representations\b',
            re.IGNORECASE,
        ),
        'ICLR',
    ),
    (
        re.compile(
            r'\bicml\b|\binternational\s+conference\s+on\s+machine\s+learning\b', re.IGNORECASE
        ),
        'ICML',
    ),
    (
        re.compile(r'\bcvpr\b|\bcomputer\s+vision\s+and\s+pattern\s+recognition\b', re.IGNORECASE),
        'CVPR',
    ),
    (
        re.compile(
            r'\biccv\b|\binternational\s+conference\s+on\s+computer\s+vision\b', re.IGNORECASE
        ),
        'ICCV',
    ),
    (
        re.compile(r'\beccv\b|\beuropean\s+conference\s+on\s+computer\s+vision\b', re.IGNORECASE),
        'ECCV',
    ),
    (re.compile(r'\bACL\b'), 'ACL'),
    (re.compile(r'\bEMNLP\b'), 'EMNLP'),
    (re.compile(r'\bNAACL\b'), 'NAACL'),
    (re.compile(r'\bAAAI\b'), 'AAAI'),
    (re.compile(r'\bIJCAI\b'), 'IJCAI'),
    (re.compile(r'\bSIGKDD\b|\bKDD\b'), 'KDD'),
    (
        re.compile(r'\bJMLR\b|\bjournal\s+of\s+machine\s+learning\s+research\b', re.IGNORECASE),
        'JMLR',
    ),
    (
        re.compile(
            r'\bTMLR\b|\btransactions\s+on\s+machine\s+learning\s+research\b', re.IGNORECASE
        ),
        'TMLR',
    ),
    (
        re.compile(r'\bproc\.?\s*spie\b|\bspie\b', re.IGNORECASE),
        'Proc. SPIE',
    ),
    (
        re.compile(r'\baip\s+conf\.?\s*proc\.?', re.IGNORECASE),
        'AIP Conf. Proc.',
    ),
    (
        re.compile(r'\b(?:proceedings\s+of\s+)?iau\s+symposium\b|\biaus\s+\d+', re.IGNORECASE),
        'IAU Symp.',
    ),
    (
        re.compile(
            r'\badvancing\s+astrophysics\s+with\s+(?:the\s+)?ska\s*ii\b|\baaskaii\b', re.IGNORECASE
        ),
        'AASKA II',
    ),
    (
        re.compile(r'\bphysics\s+and\s+the\s+cosmos\b', re.IGNORECASE),
        'Physics and the Cosmos',
    ),
    (
        re.compile(r'\bacta\s+polytechnica\b', re.IGNORECASE),
        'Acta Polytechnica',
    ),
    (
        re.compile(r'\bieee\s+transactions\s+on\s+nuclear\s+science\b', re.IGNORECASE),
        'IEEE Trans. Nucl. Sci.',
    ),
    (
        re.compile(r'\bindian\s+journal\s+of\s+physics\b', re.IGNORECASE),
        'Indian J. Phys.',
    ),
    (
        re.compile(r'\bturkish\s+journal\s+of\s+physics\b', re.IGNORECASE),
        'Turk. J. Phys.',
    ),
    (
        re.compile(r'\bserbian\s+astronomical\s+journal\b', re.IGNORECASE),
        'Serb. Astron. J.',
    ),
    (
        re.compile(
            r'\bphilosophical\s+transactions\s+(?:of\s+the\s+royal\s+society\s+)?a\b',
            re.IGNORECASE,
        ),
        'Phil. Trans. R. Soc. A',
    ),
    (
        re.compile(r'\bfortschritte\s+der\s+physik\b', re.IGNORECASE),
        'Fortschr. Phys.',
    ),
    (
        re.compile(r'\bj\.?\s*korean\s+phys\.?\s*soc\.?', re.IGNORECASE),
        'J. Korean Phys. Soc.',
    ),
)

# Short English words that are real journals only in isolated journal slots,
# never when matched freely across arbitrary comment prose.
_STRICT_JOURNAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'\bnature\b', re.IGNORECASE), 'Nature'),
    (re.compile(r'\bscience\b', re.IGNORECASE), 'Science'),
    (re.compile(r'\buniverse\b', re.IGNORECASE), 'Universe'),
    (re.compile(r'\bgalaxies\b', re.IGNORECASE), 'Galaxies'),
    (re.compile(r'\bsymmetry\b', re.IGNORECASE), 'Symmetry'),
    (re.compile(r'\bplasma\b', re.IGNORECASE), 'Plasma'),
    (re.compile(r'^aas$', re.IGNORECASE), 'AAS Journals'),
)

# DOI prefix -> canonical journal name (longest / most specific first).
_DOI_PREFIX_JOURNALS: tuple[tuple[str, str], ...] = (
    ('10.3847/1538-4357/', 'ApJ'),
    ('10.3847/2041-8213/', 'ApJL'),
    ('10.3847/1538-4365/', 'ApJS'),
    ('10.3847/1538-3881/', 'AJ'),
    ('10.3847/2515-5172/', 'RNAAS'),
    ('10.1051/0004-6361/', 'A&A'),
    ('10.1051/epjconf/', 'EPJ Web Conf.'),
    ('10.1093/mnrasl/', 'MNRAS Letters'),
    ('10.1093/mnras/', 'MNRAS'),
    ('10.1093/pasj/', 'PASJ'),
    ('10.1093/rasti/', 'RASTI'),
    ('10.1088/1538-3873/', 'PASP'),
    ('10.1017/pasa.', 'PASA'),
    ('10.1088/1674-4527/', 'RAA'),
    ('10.1088/1475-7516/', 'JCAP'),
    ('10.1007/jhep', 'JHEP'),
    ('10.1016/j.jheap.', 'JHEAp'),
    ('10.3724/phea-', 'PHEA'),
    ('10.1088/1361-6382/', 'CQG'),
    ('10.1088/1674-1137/', 'Chin. Phys. C'),
    ('10.1088/0256-307x/', 'Chin. Phys. Lett.'),
    ('10.1140/epjc/', 'EPJC'),
    ('10.1038/s41586-', 'Nature'),
    ('10.1038/s41550-', 'Nature Astronomy'),
    ('10.1038/s41567-', 'Nature Physics'),
    ('10.1038/s41467-', 'Nature Communications'),
    ('10.1038/s42005-', 'Commun. Phys.'),
    ('10.1038/s41598-', 'Sci. Rep.'),
    ('10.1126/sciadv.', 'Science Advances'),
    ('10.1126/science.', 'Science'),
    ('10.1103/physrevlett.', 'PRL'),
    ('10.1103/physrevd.', 'PRD'),
    ('10.1103/physrevc.', 'PRC'),
    ('10.1103/physrevb.', 'PRB'),
    ('10.1103/physreva.', 'PRA'),
    ('10.1103/physreve.', 'PRE'),
    ('10.1103/physrevx.', 'PRX'),
    ('10.1103/physrevresearch.', 'PRR'),
    ('10.1016/j.physletb.', 'PLB'),
    ('10.1016/j.astropartphys.', 'Astropart. Phys.'),
    ('10.1016/j.ascom.', 'Astron. Comput.'),
    ('10.1016/j.asr.', 'Adv. Space Res.'),
    ('10.1016/j.dark.', 'Phys. Dark Univ.'),
    ('10.1016/j.newar.', 'New Astron. Rev.'),
    ('10.1016/j.nuclphysb.', 'Nucl. Phys. B'),
    ('10.3390/universe', 'Universe'),
    ('10.3390/galaxies', 'Galaxies'),
    ('10.3390/sym', 'Symmetry'),
    ('10.3390/astronomy', 'Astronomy'),
    ('10.22323/', 'PoS'),
    ('10.1117/', 'Proc. SPIE'),
    ('10.1063/', 'AIP Conf. Proc.'),
    ('10.1007/s11433-', 'SCPMA'),
    ('10.1360/s11433-', 'SCPMA'),
    ('10.1134/s10637737', 'Astronomy Letters'),
    ('10.1134/s10637729', 'Astronomy Reports'),
    ('10.1007/s10509-', 'Ap&SS'),
    ('10.21105/astro.', 'OJA'),
    ('10.1146/annurev-astro-', 'ARA&A'),
    ('10.1146/annurev-nucl-', 'ARNPS'),
    ('10.14311/ap.', 'Acta Polytechnica'),
    ('10.1029/', 'Space Weather'),
)

# ADS bibcode journal stem lookup (e.g. "2026ApJ..1002..180M").
_BIBCODE_RE = re.compile(r'^(?:19|20)\d{2}([A-Za-z&]{2,8})\.+')
_BIBCODE_MAP = {
    'apj': 'ApJ',
    'apjl': 'ApJL',
    'apjs': 'ApJS',
    'aj': 'AJ',
    'a&a': 'A&A',
    'mnras': 'MNRAS',
    'pasj': 'PASJ',
    'pasp': 'PASP',
    'pasa': 'PASA',
    'prd': 'PRD',
    'prl': 'PRL',
    'jcap': 'JCAP',
    'jhep': 'JHEP',
    'raa': 'RAA',
    'natas': 'Nature Astronomy',
    'natur': 'Nature',
    'sci': 'Science',
}

_URL_RE = re.compile(r'https?://\S+', re.IGNORECASE)
_MONTHS_PAT = (
    r'january|february|march|april|may|june|july|august|september|october|november|december|'
    r'jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec'
)
_JREF_PREFIX_RE = re.compile(
    r'^(?:(?:published|accepted|submitted|to\s+appear|in\s+press)(?:\s+for\s+publication)?\s+'
    r'(?:in|by|to)\s+(?:the\s+)?|'
    r'\(?(?:19|20)\d{2}\)?\s*,?\s*)',
    re.IGNORECASE,
)
_JREF_TAIL_RE = re.compile(
    rf'(?:,\s*(?:vol(?:ume)?\.?|issue|no\.?|pp?\.?|id\.?|{_MONTHS_PAT}|\d)|'
    rf':\s*(?:vol(?:ume)?\.?|issue|no\.?|\d)|'
    rf'\s+(?:vol(?:ume)?\.?|issue|no\.?)\b|'
    rf'\s+\(?\d{{1,4}}\b)',
    re.IGNORECASE,
)
_COMMENT_TAIL_RE = re.compile(
    rf'\s+(?:on\s+(?:\d|{_MONTHS_PAT})|as\s+of\b|after\b|following\b|'
    rf'for\s+(?:review|minor|major|publication)\b|as\s+a\b|comments?\b|'
    rf'published\s+by\b|and\s+(?:accepted|revised|awaiting|coordinated|matched)\b|'
    rf'by\s+springer\b|in\s+the\b|special\s+issue\b|main\s+journal\b|vol(?:ume)?\.?\b|issue\b|'
    rf'on\s*$|\d)',
    re.IGNORECASE,
)

# Reject truncated fragments, publishers, or generic non-journal nouns in fallback.
_BAD_FALLBACK_JOURNALS = frozenset(
    {
        'phys',
        'phys rev',
        'sci',
        'rev',
        'proc',
        'proceedings',
        'journal',
        'journal of',
        'a journal',
        'special issue',
        'oxford university press',
        'springer',
        'elsevier',
        'wiley',
        'sissa',
        'aps',
        'observatory',
        'published',
        'accepted',
        'submitted',
        'preprint',
        'review',
        'letter',
        'letters',
        'book',
        'chapter',
        'proceedings of',
        'publication',
        'publication in',
        'matches the',
    }
)
_BAD_COMMENT_LEAD_RE = re.compile(
    r'^(?:a|an|the|one|two|three|four|five|six|seven|this|next|few|several|due|'
    r'shortly|soon|publication|matches|press|review|days?|weeks?|months?)\b',
    re.IGNORECASE,
)

# status-anchored journal clause extraction from arXiv comments;
# allows single-word abbreviation periods like "Phys. Rev. D" while stopping at
# semicolons, newlines, or sentence breaks
_CLAUSE_BODY = r'([^;\n()\[\]]+?)(?=\.\s+(?:\d|[A-Z][a-z]+\s)|[;\n()\[\]]|$)'
_STATUS_CLAUSE_RES: dict[str, tuple[re.Pattern[str], ...]] = {
    'published': (
        re.compile(
            rf'\bpublished(?:\s+online)?\s+(?:in|by|at|to)\s+(?:the\s+)?["\'`\u201c]?{_CLAUSE_BODY}',
            re.IGNORECASE,
        ),
        re.compile(
            r'\bpublished\s+(?:article|version)\s*\[([^\]]+)\]',
            re.IGNORECASE,
        ),
    ),
    'accepted': (
        re.compile(
            r'\b(?:accepted|approved)(?:\s*\([^)]*\))?'
            r'(?:\s+(?:for\s+publication|to\s+be\s+published))?'
            rf'\s+(?:in|by|to|for|at)\s+(?:the\s+)?["\'`\u201c]?{_CLAUSE_BODY}',
            re.IGNORECASE,
        ),
        re.compile(
            r'\b(?:in\s+press|to\s+be\s+published|will\s+be\s+published|to\s+appear)'
            rf'\s+(?:in|by|at)\s+(?:the\s+)?["\'`\u201c]?{_CLAUSE_BODY}',
            re.IGNORECASE,
        ),
    ),
    'submitted': (
        re.compile(
            r'\b(?:re)?submitted(?:\s+for\s+publication)?\s+(?:to|in|at)\s+'
            rf'(?:the\s+)?["\'`\u201c]?{_CLAUSE_BODY}',
            re.IGNORECASE,
        ),
        re.compile(
            r'\b(?:under|in)\s+review\s+(?:at|in|by|for|with)\s+'
            rf'(?:the\s+)?["\'`\u201c]?{_CLAUSE_BODY}',
            re.IGNORECASE,
        ),
    ),
}

_EXPLICIT_PUBLISHED_RE = re.compile(
    r'\b(?:'
    r'(?:has\s+been\s+|now\s+|already\s+|and\s+|version\s+)?published\s+(?:online\s+)?(?:in|by|at|to)\b|'
    r'matches\s+(?:the\s+)?published\b|'
    r'the\s+published\s+(?:article|version)\b|'
    r'published\s+version\s+(?:is|available|at)\b'
    r')'
    r'|(?:^|[.;,]\s*)published(?:\s+online)?(?=\s|$|[.;,])'
    r'|\b(?:apj|apjl|apjs|a&a|mnras|prd|prl|pasj|pasp|pasa|raa|jcap|jhep|jheap|nature|science)\s+published\b',
    re.IGNORECASE,
)
_FALSE_PUBLISHED_RE = re.compile(
    r'\b(?:'
    r'not\s+(?:yet\s+)?published|'
    r'unpublished|'
    r'previously\s+published|'
    r'to\s+be\s+published|'
    r'will\s+be\s+published|'
    r'published\s+by\s+(?:the\s+)?(?:oxford\s+university\s+press|cambridge\s+university\s+press|'
    r'springer|elsevier|wiley|iop|aip|aps|[\w\s]{0,30}(?:observatory|university|academy|press))'
    r')\b',
    re.IGNORECASE,
)
_EXPLICIT_ACCEPTED_RE = re.compile(
    r'\b(?:'
    r'accepted\b|'
    r'in\s+press\b|'
    r'approved\s+for\s+publication\b|'
    r'to\s+be\s+published\b|'
    r'will\s+be\s+published\b|'
    r'to\s+appear\s+(?:in|on)\b'
    r')',
    re.IGNORECASE,
)
_FALSE_ACCEPTED_RE = re.compile(r'\bnot\s+(?:yet\s+)?accepted\b', re.IGNORECASE)
_EXPLICIT_SUBMITTED_RE = re.compile(
    r'\b(?:(?:re)?submitted|under\s+review|in\s+review|invited\s+submission)\b',
    re.IGNORECASE,
)
_THESIS_RE = re.compile(
    r'\b(?:ph\.?\s*d\.?\s+thesis|doctoral\s+thesis|master(?:\'?s)?\s+thesis|dissertation)\b',
    re.IGNORECASE,
)

_STATUS_WORD_EN = {
    '已发表': 'Published',
    '已接收': 'Accepted',
    '已投稿': 'Submitted',
}
_STATUS_LABEL_RE = re.compile(r'^(Published|Accepted|Submitted)(?:\s*\((.+)\))?$')


def _unescape_tex(text: str) -> str:
    """Normalize TeX-escaped ampersands (e.g. ``A\\&A``) and whitespace."""
    return (text or '').replace(r'\&', '&').strip()


def is_report_number(text: str) -> bool:
    """Return True when ``text`` is a lab/preprint report number, not a journal ref."""
    raw = _unescape_tex(text)
    if not raw:
        return False
    if _REPORT_PREFIX_RE.match(raw):
        return True
    # PoS proceedings IDs like "PoS(ARENA2026)002" or "PoS-ECRS2026-041" are real publications.
    if re.match(r'^pos(?:\(|--|-|\s)', raw, re.IGNORECASE):
        return False
    return bool(_GENERIC_REPORT_CODE_RE.match(raw) and re.search(r'\d', raw))


def _match_known_journal(text: str, *, allow_strict: bool = False) -> str:
    """Match a canonical journal name in ``text``."""
    norm = _unescape_tex(text)
    if not norm:
        return ''
    for pattern, canonical in _JOURNAL_PATTERNS:
        if pattern.search(norm):
            return canonical
    if allow_strict:
        for pattern, canonical in _STRICT_JOURNAL_PATTERNS:
            if pattern.search(norm):
                return canonical
    return ''


def _extract_journal_from_doi(doi: str) -> str:
    """Resolve a canonical journal name from a paper DOI when unambiguous."""
    low = (doi or '').strip().lower()
    if not low:
        return ''
    for prefix, canonical in _DOI_PREFIX_JOURNALS:
        if low.startswith(prefix):
            return canonical
    return ''


def _clean_fallback_journal(raw: str, *, from_comment: bool = False) -> str:
    """Clean a raw fallback journal name and reject noisy/non-journal strings."""
    text = _URL_RE.sub('', _unescape_tex(raw)).strip()
    if not text or is_report_number(text):
        return ''

    m_bib = _BIBCODE_RE.match(text)
    if m_bib:
        return _BIBCODE_MAP.get(m_bib.group(1).lower(), '')

    text = _JREF_PREFIX_RE.sub('', text).strip()
    if not text:
        return ''

    # strip leading author citations like "Wang et al. 2026, ..."
    if re.search(r'\bet\s+al\.?\b', text, re.IGNORECASE):
        after_etal = re.split(
            r'\bet\s+al\.?,?\s*(?:\(?(?:19|20)\d{2}\)?\s*,?\s*)?', text, maxsplit=1
        )
        if len(after_etal) == 2 and after_etal[1].strip():
            text = after_etal[1].strip()
        else:
            return ''

    tail_re = _COMMENT_TAIL_RE if from_comment else _JREF_TAIL_RE
    m_tail = tail_re.search(text)
    if m_tail:
        text = text[: m_tail.start()].strip()

    # keep only the primary journal name before column/subtitle commas
    if ',' in text:
        text = text.split(',', 1)[0].strip()

    text = text.strip(' "\'`\u201c\u201d()[]{}:;,.-')
    if not text:
        return ''

    # re-check canonical registry after trimming boilerplate
    known = _match_known_journal(text, allow_strict=True)
    if known:
        return known

    low = text.lower()
    if low in _BAD_FALLBACK_JOURNALS:
        return ''
    if from_comment and _BAD_COMMENT_LEAD_RE.match(low):
        return ''
    if len(text) <= 2 or len(text) > 36:
        return ''
    if re.fullmatch(r'[\d\s\-/.]+', text):
        return ''
    if re.search(
        r'\b(?:conference|workshop|meeting|symposium|held\s+in|edited\s+by|'
        r'proceedings|observatory|university|special\s+issue|data\s+release)\b',
        low,
    ):
        return ''
    # reject plain single words (likely city/person names) while allowing mixed-case acronyms like CoRL
    if (
        from_comment
        and ' ' not in text
        and not text.isupper()
        and not re.search(r'[A-Z].*[A-Z]', text)
    ):
        return ''
    return text


def _extract_journal_from_jref(journal_ref: str) -> str:
    """Extract and canonicalize the journal name from an arXiv ``journal_ref``."""
    raw = _unescape_tex(journal_ref)
    if not raw or is_report_number(raw):
        return ''
    known = _match_known_journal(raw, allow_strict=True)
    if known:
        return known
    return _clean_fallback_journal(raw, from_comment=False)


def _extract_journal_from_comment(comment: str, status_kind: str = '') -> str:
    """Extract a canonical journal name anchored to the status phrase in ``comment``."""
    raw = _unescape_tex(comment)
    if not raw:
        return ''

    clause_patterns = (
        _STATUS_CLAUSE_RES.get(status_kind, ())
        if status_kind
        else (
            _STATUS_CLAUSE_RES['published']
            + _STATUS_CLAUSE_RES['accepted']
            + _STATUS_CLAUSE_RES['submitted']
        )
    )
    clauses: list[str] = []
    for pat in clause_patterns:
        for match in pat.finditer(raw):
            clause = match.group(1).strip()
            if not clause:
                continue
            clauses.append(clause)
            known = _match_known_journal(clause, allow_strict=True)
            if known:
                return known

    # scan full comment for unambiguous known journals before falling
    # back to raw clause cleaning (handles "A&A accepted" or "in (PASJ) ...")
    known_full = _match_known_journal(raw, allow_strict=False)
    if known_full:
        return known_full

    for clause in clauses:
        cleaned = _clean_fallback_journal(clause, from_comment=True)
        if cleaned:
            return cleaned
    return ''


def _resolve_journal(status_kind: str, comment: str, journal_ref: str, doi: str) -> str:
    """Resolve the best canonical journal name across metadata fields."""
    if journal_ref and not is_report_number(journal_ref):
        j_ref = _extract_journal_from_jref(journal_ref)
        if j_ref:
            return j_ref
    j_cmt = _extract_journal_from_comment(comment, status_kind=status_kind)
    if j_cmt:
        return j_cmt
    return _extract_journal_from_doi(doi)


def _has_true_published_comment(comment: str) -> bool:
    """Return True when ``comment`` states the paper is already published."""
    if not comment:
        return False
    scrubbed = _FALSE_PUBLISHED_RE.sub(' ', _unescape_tex(comment))
    return bool(_EXPLICIT_PUBLISHED_RE.search(scrubbed))


def _has_true_accepted_comment(comment: str) -> bool:
    """Return True when ``comment`` states the paper is accepted / in press."""
    if not comment:
        return False
    scrubbed = _FALSE_ACCEPTED_RE.sub(' ', _unescape_tex(comment))
    if not _EXPLICIT_ACCEPTED_RE.search(scrubbed):
        return False
    # "Submitted to X. To be published in Special Issue" (without accepted/in press)
    # is still a submission, not yet accepted.
    return not (
        _EXPLICIT_SUBMITTED_RE.search(scrubbed)
        and not re.search(
            r'\b(?:accepted|in\s+press|approved\s+for\s+publication)\b',
            scrubbed,
            re.IGNORECASE,
        )
    )


def normalize_status_label(label: str) -> str:
    """Normalize legacy Chinese and noisy status labels into canonical English badges.

    Args:
        label: Raw badge string, possibly containing legacy Chinese markers or
            un-normalized journal strings.

    Returns:
        Normalized English badge label, or ``''`` when input is empty or invalid.
    """
    raw = _unescape_tex(label)
    if not raw:
        return ''

    status_word = ''
    journal_raw = ''
    for zh, en in _STATUS_WORD_EN.items():
        if raw == zh:
            return en
        m_prefix = re.match(rf'^{zh}\s*\((.+)\)$', raw)
        if m_prefix:
            status_word = en
            journal_raw = m_prefix.group(1).strip()
            break
        m_suffix = re.match(rf'^(.+?)\s+{zh}$', raw)
        if m_suffix:
            status_word = en
            journal_raw = m_suffix.group(1).strip()
            break
        if raw.startswith(zh + ' '):
            status_word = en
            journal_raw = raw[len(zh) :].strip()
            break

    if not status_word:
        m_en = _STATUS_LABEL_RE.match(raw)
        if not m_en:
            return raw
        status_word = m_en.group(1)
        journal_raw = (m_en.group(2) or '').strip()

    if not journal_raw:
        return status_word
    if is_report_number(journal_raw):
        return status_word

    canonical = _match_known_journal(journal_raw, allow_strict=True)
    if not canonical:
        canonical = _clean_fallback_journal(journal_raw, from_comment=False)
    return f'{status_word} ({canonical})' if canonical else status_word


def classify_pub_status(comment: str, journal_ref: str, doi: str) -> tuple[str, str]:
    """Infer publication status and canonical journal badge from arXiv metadata.

    Detection priority (most deterministic first):
        1. Valid ``journal_ref`` (excluding institutional report numbers) -> published
           (or accepted/submitted if the field explicitly states so)
        2. ``comment`` explicitly states published (excluding "to be published" /
           "previously published" / publisher boilerplate)
        3. ``comment`` states accepted / in press / to appear / to be published -> accepted
        4. ``comment`` states submitted / under review -> submitted
        5. ``doi`` present with no other status hint (and not a thesis) -> accepted
        6. otherwise -> preprint (no badge displayed)

    Args:
        comment: The arXiv submission comment field, possibly empty.
        journal_ref: The arXiv ``journal_ref`` field, possibly empty.
        doi: The arXiv ``doi`` field, possibly empty.

    Returns:
        A pair ``(status_class, label)`` where ``status_class`` is one of
        ``'published'``, ``'accepted'``, ``'submitted'``, ``'preprint'`` and
        ``label`` is the rendered English tag (empty for preprint).
    """
    cmt = _unescape_tex(comment)
    jref = _unescape_tex(journal_ref)
    doi_s = (doi or '').strip()

    if jref and not is_report_number(jref):
        if re.match(r'^\s*(?:re)?submitted\b|^\s*under\s+review\b', jref, re.IGNORECASE):
            journal = _resolve_journal('submitted', cmt, jref, doi_s)
            return ('submitted', f'Submitted ({journal})' if journal else 'Submitted')
        if re.match(
            r'^\s*(?:accepted|in\s+press|to\s+appear|to\s+be\s+published)\b', jref, re.IGNORECASE
        ):
            journal = _resolve_journal('accepted', cmt, jref, doi_s)
            return ('accepted', f'Accepted ({journal})' if journal else 'Accepted')
        journal = _resolve_journal('published', cmt, jref, doi_s)
        return ('published', f'Published ({journal})' if journal else 'Published')

    has_pub = _has_true_published_comment(cmt)
    has_acc = _has_true_accepted_comment(cmt)

    if has_pub and (
        not has_acc
        or re.search(
            r'\b(?:and\s+published\s+in|now\s+published\s+in|matches\s+(?:the\s+)?published)\b',
            cmt,
            re.IGNORECASE,
        )
    ):
        journal = _resolve_journal('published', cmt, '', doi_s)
        return ('published', f'Published ({journal})' if journal else 'Published')

    if has_acc:
        journal = _resolve_journal('accepted', cmt, '', doi_s)
        return ('accepted', f'Accepted ({journal})' if journal else 'Accepted')

    if _EXPLICIT_SUBMITTED_RE.search(cmt):
        journal = _resolve_journal('submitted', cmt, '', doi_s)
        return ('submitted', f'Submitted ({journal})' if journal else 'Submitted')

    if doi_s and not _THESIS_RE.search(cmt):
        journal = _extract_journal_from_doi(doi_s)
        return ('accepted', f'Accepted ({journal})' if journal else 'Accepted')

    return ('preprint', '')


PUB_STATUS_RANK: dict[str, int] = {
    'preprint': 0,
    'submitted': 0,
    'accepted': 1,
    'published': 2,
    'withdrawn': 3,
}


def _normalize_pub_status_key(status: str) -> str:
    clean = str(status or '').strip().lower()
    if clean in ('', 'preprint'):
        return 'submitted'
    return clean if clean in PUB_STATUS_RANK else 'submitted'


def merge_pub_status(
    base_status: str,
    base_label: str,
    incoming_status: str,
    incoming_label: str,
    *,
    allow_unwithdraw: bool = False,
) -> tuple[str, str]:
    """Merge an existing publication status with a newly observed status monotonically.

    Status precedence follows ``submitted < accepted < published < withdrawn``.
    A lower-ranked status never overwrites a higher-ranked one unless
    ``allow_unwithdraw=True`` and a higher arXiv version explicitly cleared a
    previous withdrawal. On equal rank, a more specific journal label (e.g.
    ``'Published (ApJ)'`` over ``'Published'`` or ``''``) wins.

    Args:
        base_status: Existing stored status key.
        base_label: Existing stored display label.
        incoming_status: Newly observed status key.
        incoming_label: Newly observed display label.
        allow_unwithdraw: Allow clearing ``'withdrawn'`` when a newer arXiv
            version arrives without withdrawal wording.

    Returns:
        Merged ``(status_key, normalized_label)`` pair.
    """
    eff_base_status = _normalize_pub_status_key(base_status)
    eff_base_label = normalize_status_label(str(base_label or ''))
    eff_in_status = _normalize_pub_status_key(incoming_status)
    eff_in_label = normalize_status_label(str(incoming_label or ''))

    if eff_in_status == 'withdrawn':
        return ('withdrawn', 'Withdrawn')
    if eff_base_status == 'withdrawn':
        if allow_unwithdraw:
            return (eff_in_status, eff_in_label)
        return ('withdrawn', 'Withdrawn')

    base_rank = PUB_STATUS_RANK.get(eff_base_status, 0)
    in_rank = PUB_STATUS_RANK.get(eff_in_status, 0)
    if in_rank > base_rank:
        return (eff_in_status, eff_in_label or eff_base_label)
    if in_rank < base_rank:
        return (eff_base_status, eff_base_label)

    # Equal rank: prefer the label that carries journal detail (e.g. parentheses) or is non-empty.
    if eff_in_label and (
        not eff_base_label
        or eff_base_label == 'Submitted'
        or ('(' in eff_in_label and '(' not in eff_base_label)
    ):
        return (eff_in_status, eff_in_label)
    return (eff_base_status, eff_base_label or eff_in_label)
