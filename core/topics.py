"""Single-source topic taxonomy, prompt lines, classifier, and active profile state."""

from html import unescape as _html_unescape
import re
import warnings

from core.profiles import BUILTIN_PROFILES, DomainProfile, TopicSpec, resolve_domain_profile

# maps legacy astro-ph.HE labels, slugs, and short names (lowercased) to an
# intermediate key so historical migration can distinguish SNe/TDE, BH/Jet,
# and Theory/Inst before collapsing to canonical slugs.
LEGACY_RAW_TO_KEY: dict[str, str] = {
    '河外快 x 射线暂现源（efxt / fxt）': 'efxt',
    'extragalactic fast x-ray transients (efxt / fxt)': 'efxt',
    'efxt': 'efxt',
    'fxt': 'efxt',
    '超新星、千新星与瞬变源（sne / kilonova / tde / fbot）': 'sne_tde',
    'supernovae, kilonovae & transients (sne / tde)': 'sne_tde',
    'sne/tde': 'sne_tde',
    'sne_tde': 'sne_tde',
    '活动星系核与耀变体（agn / blazar / quasar）': 'agn',
    'active galactic nuclei & blazars (agn)': 'agn',
    '致密双星合并与引力波多信使（gw / compact mergers）': 'gw',
    'compact binary mergers & gravitational waves (gw)': 'gw',
    'x 射线双星与吸积物理（xrb / accretion / disk-jet）': 'xrb',
    'x-ray binaries & accretion (xrb)': 'xrb',
    'xrb': 'xrb',
    '黑洞与相对论喷流（bh / jets / smbh）': 'bh_jet',
    'black holes & relativistic jets (bh / jet)': 'bh_jet',
    'bh/jet': 'bh_jet',
    'bh_jet': 'bh_jet',
    '宇宙射线与高能中微子（uhecr / galactic cr / he ν）': 'cr_nu',
    '甚高能与超高能伽马射线天文（vhe / uhe γ-ray）': 'vhe',
    'vhe / uhe gamma-ray astronomy (vhe)': 'vhe',
    '超新星遗迹、星际介质与星系团（snr / ism / icm）': 'snr_ism',
    'supernova remnants, ism & galaxy clusters (snr / ism)': 'snr_ism',
    'snr/ism': 'snr_ism',
    'snr_ism': 'snr_ism',
    '理论、数值方法与仪器（theory / numerical / instrumentation）': 'theory_inst',
    'theory, numerical methods & instrumentation': 'theory_inst',
    'theory/inst': 'theory_inst',
    'theory_inst': 'theory_inst',
}

_LEGACY_TO_CANONICAL_SLUG: dict[str, str] = {
    'efxt': 'efxt',
    'sne_tde': 'sne_kn',
    'agn': 'agn',
    'gw': 'gw',
    'xrb': 'xrb_wd',
    'bh_jet': 'bh_gr',
    'cr_nu': 'cr_nu',
    'vhe': 'vhe',
    'snr_ism': 'snr_icm',
    'theory_inst': 'inst_ml',
}

_RX_INST_ONLY = re.compile(
    r'\b(calibration|database design|onboard catalog|inner-core x-ray optic|detector|fabrication|pipeline|simulator)\b',
    re.I,
)
_RX_FXT = re.compile(
    r'\b(fast x-ray transients?|efxts?|fxts?|ep\s*2\d\d{4}[a-z]?|wxt\s*2\d\d{4}|lfbots?)\b',
    re.I,
)
_RX_EP = re.compile(r'\b(einstein probe|ep-wxt|ep-fxt)\b', re.I)
_RX_TDE = re.compile(
    r'\b(tidal disruption|\btdes?\b|quasi-periodic eruptions?|\bqpes?\b|changing-look agn|nuclear transients?|gsn 069)\b',
    re.I,
)
_RX_WD = re.compile(
    r'\b(cataclysmic variables?|classical novae?|recurrent novae?|symbiotic stars?|am cvn|accreting white dwarfs?|intermediate polars?)\b',
    re.I,
)
_RX_TYPE_IA = re.compile(r'\b(type ia|thermonuclear supernova)\b', re.I)
_RX_DM_TITLE = re.compile(
    r'\b(dark matter|axions?|alps?\b|primordial black holes?|\bpbhs?\b|wimps?|dark photons?|lorentz invariance|lorentz violation|sterile neutrinos?|ultralight bosons?|boson stars?|cosmic strings?|fifth force)\b',
    re.I,
)
_RX_DM = re.compile(
    r'\b(dark matter|axions?|alps?\b|primordial black holes?|\bpbhs?\b|wimps?|dark photons?|lorentz invariance|lorentz violation|sterile neutrinos?|ultralight|sub-gev|fifth force|phase transitions?|cosmic strings?|birefringence|hawking radiation|millicharged)\b',
    re.I,
)
_RX_INST = re.compile(
    r'\b(detectors?|calibrat\w*|instrument\w*|polarimeters?|spectrometers?|scintillators?|bolometers?|x-ray optics?|onboard|cube-?sats?|data release|pipelines?|software|\bgpus?\b|machine learning|neural networks?|deep learning|normalizing flows?|simulation-based inference|gaussian random field|image subtraction|undersampled)\b',
    re.I,
)
_RX_PLASMA = re.compile(
    r'\b(magnetic reconnection|particle-in-cell|pic simulations?|collisionless shocks?|shock polars?|oblique shocks?|beam-plasma|weibel|kelvin-helmholtz|turbulence|magnetohydrodynamic|\bmhd\b|grmhd|radiative transfer|pair-plasma|streaming plasma)\b',
    re.I,
)
_RX_STRONG_GR = re.compile(
    r'\b(event horizon telescope|\beht\b|black hole shadow|photon ring|sgr a\*|sagittarius a\*|m87\*|kerr|schwarzschild|geodesics?|quasinormal|cauchy horizon|regular black holes?|scalarized|braneworld|wormholes?|hawking|evaporating black hole|intermediate-mass black holes?|\bimbhs?\b|loss cone|white hole)\b',
    re.I,
)
_RX_AGN = re.compile(
    r'\b(blazars?|quasars?|seyfert|fanaroff-riley|radio galax\w*|active galactic|\bagns?\b)\b',
    re.I,
)
_RX_XRB = re.compile(
    r'\b(x-ray binar\w*|microquasars?|cyg x-1|gx 339|maxi j|ultraluminous x-ray|\bulxs?\b)\b',
    re.I,
)

PROFILE_STARTUP_ERROR: str | None = None
try:
    _active_profile: DomainProfile = resolve_domain_profile()
except ValueError as _profile_exc:
    PROFILE_STARTUP_ERROR = str(_profile_exc)
    warnings.warn(
        f'Falling back to general topic profile: {_profile_exc}',
        UserWarning,
        stacklevel=1,
    )
    _active_profile = BUILTIN_PROFILES['general']
TOPICS: tuple[TopicSpec, ...] = _active_profile.topics
TOPIC_BY_SLUG: dict[str, TopicSpec] = {topic.slug: topic for topic in TOPICS}
TOPIC_BY_LABEL: dict[str, TopicSpec] = {topic.label: topic for topic in TOPICS}
TOPIC_BY_SHORT: dict[str, TopicSpec] = {topic.short.lower(): topic for topic in TOPICS}


def reload_active_profile() -> DomainProfile:
    """Re-resolve the active ``DomainProfile`` and refresh topic lookup tables.

    Returns:
        Newly active ``DomainProfile``.

    Raises:
        ValueError: If ``DOMAIN_PROFILE`` or ``TOPICS_FILE`` is invalid.
    """
    global PROFILE_STARTUP_ERROR, _active_profile, TOPICS, TOPIC_BY_SLUG
    global TOPIC_BY_LABEL, TOPIC_BY_SHORT
    _active_profile = resolve_domain_profile()
    PROFILE_STARTUP_ERROR = None
    TOPICS = _active_profile.topics
    TOPIC_BY_SLUG = {topic.slug: topic for topic in TOPICS}
    TOPIC_BY_LABEL = {topic.label: topic for topic in TOPICS}
    TOPIC_BY_SHORT = {topic.short.lower(): topic for topic in TOPICS}
    return _active_profile


def get_active_profile() -> DomainProfile:
    """Return the currently active ``DomainProfile``."""
    return _active_profile


def get_topics() -> tuple[TopicSpec, ...]:
    """Return the currently active profile's ordered ``TopicSpec`` tuple."""
    return TOPICS


def get_topic_by_slug() -> dict[str, TopicSpec]:
    """Return a copy of the active slug-to-``TopicSpec`` lookup mapping."""
    return dict(TOPIC_BY_SLUG)


def get_topic_by_short() -> dict[str, TopicSpec]:
    """Return a copy of the active lowercase-short-name-to-``TopicSpec`` mapping."""
    return dict(TOPIC_BY_SHORT)


def get_active_method_tags() -> tuple[str, ...]:
    """Return the method tags configured for the active ``DomainProfile``."""
    return _active_profile.method_tags


def resolve_topic(raw: str) -> TopicSpec | None:
    """Resolve a label, slug, or short abbreviation into a ``TopicSpec``.

    Args:
        raw: Topic label (Chinese or English, current or legacy), slug, or short name.

    Returns:
        Matching ``TopicSpec``, or ``None`` if unrecognized.
    """
    cleaned = _html_unescape(raw or '').strip().rstrip('：:').strip()
    if not cleaned:
        return None
    if cleaned in TOPIC_BY_LABEL:
        return TOPIC_BY_LABEL[cleaned]
    lower = cleaned.lower()
    if lower in TOPIC_BY_SLUG:
        return TOPIC_BY_SLUG[lower]
    if lower in TOPIC_BY_SHORT:
        return TOPIC_BY_SHORT[lower]
    if _active_profile.is_legacy_he and lower in LEGACY_RAW_TO_KEY:
        canonical = _LEGACY_TO_CANONICAL_SLUG.get(LEGACY_RAW_TO_KEY[lower], '')
        if canonical in TOPIC_BY_SLUG:
            return TOPIC_BY_SLUG[canonical]
    for spec in TOPICS:
        if spec.label.lower() == lower or spec.label_en.lower() == lower:
            return spec
    return None


def classify_legacy_key(raw: str) -> str:
    """Return an intermediate legacy or canonical slug key from a raw topic string.

    Preserves legacy HE bucket keys such as ``sne_tde``, ``bh_jet``, and
    ``theory_inst`` when ``astro-ph.HE`` is active so offline migration can
    split them using paper text.

    Args:
        raw: Topic label, slug, or short badge label.

    Returns:
        Matched legacy key or canonical topic slug, or empty string if unknown.
    """
    cleaned = _html_unescape(raw or '').strip().rstrip('：:').strip()
    if not cleaned:
        return ''
    lower = cleaned.lower()
    if _active_profile.is_legacy_he and lower in LEGACY_RAW_TO_KEY:
        return LEGACY_RAW_TO_KEY[lower]
    spec = resolve_topic(cleaned)
    return spec.slug if spec else ''


def reclassify_paper_topics(
    raw_topics: list[str],
    title: str = '',
    summary: str = '',
    categories: str = '',
    method_tag: str = '',
    zh_text: str = '',
) -> list[str]:
    """Remap raw topic tags into 1-2 orthogonal canonical topic slugs.

    When the canonical ``astro-ph.HE`` profile is active, applies historical
    regex disambiguation for legacy merged buckets; for all other profiles,
    resolves strictly against the active profile's topic table.

    Args:
        raw_topics: Existing raw labels, legacy slugs, or canonical slugs for the paper.
        title: English title of the paper.
        summary: English abstract of the paper.
        categories: Whitespace-separated arXiv categories (e.g. ``astro-ph.HE hep-ph``).
        method_tag: Extracted method tag such as ``Observation`` or ``Theory``.
        zh_text: Combined Chinese digest text used as secondary disambiguation signal.

    Returns:
        List of 1-2 canonical topic slugs ordered by relevance.
    """
    if not _active_profile.is_legacy_he:
        resolved_out: list[str] = []
        for raw in raw_topics:
            spec = resolve_topic(raw)
            if spec and spec.slug not in resolved_out:
                resolved_out.append(spec.slug)
                if len(resolved_out) >= 2:
                    break
        return resolved_out

    legacy_keys: list[str] = []
    for raw in raw_topics:
        legacy_key = classify_legacy_key(raw)
        if legacy_key and legacy_key not in legacy_keys:
            legacy_keys.append(legacy_key)

    text = f'{title} {summary}'
    cats = set((categories or '').split())
    zh = zh_text or ''

    out: list[str] = []

    def add(slug: str) -> None:
        if slug in TOPIC_BY_SLUG and slug not in out:
            out.append(slug)

    if _RX_FXT.search(text) or (_RX_EP.search(text) and not _RX_INST_ONLY.search(title or '')):
        add('efxt')

    if _RX_DM_TITLE.search(title or ''):
        add('dm_alp')

    other_non_bh = set(legacy_keys) - {'bh_jet', 'bh_gr', 'theory_inst'}

    for key in legacy_keys:
        if key == 'sne_tde':
            if _RX_TDE.search(text) or '潮汐瓦解' in zh or '准周期爆发' in zh:
                add('tde_qpe')
            elif _RX_WD.search(text) and not _RX_TYPE_IA.search(text):
                add('xrb_wd')
            else:
                add('sne_kn')
        elif key == 'xrb':
            add('xrb_wd')
        elif key == 'snr_ism':
            add('snr_icm')
        elif key == 'theory_inst':
            matched_ti = False
            if _RX_DM.search(text) or ('hep-ph' in cats and 'cr_nu' not in legacy_keys):
                add('dm_alp')
                matched_ti = True
            if (
                'astro-ph.IM' in cats
                or _RX_INST.search(title or '')
                or (_RX_INST.search(text) and not _RX_PLASMA.search(title or ''))
            ):
                add('inst_ml')
                matched_ti = True
            if 'physics.plasm-ph' in cats or _RX_PLASMA.search(text):
                add('plasma')
                matched_ti = True
            if not matched_ti:
                add('inst_ml' if method_tag == 'Observation' else 'plasma')
        elif key == 'bh_jet':
            has_host = bool(other_non_bh & {'agn', 'xrb', 'xrb_wd', 'gw', 'grb'}) or (
                'tde_qpe' in out
            )
            if has_host:
                if _RX_STRONG_GR.search(text):
                    add('bh_gr')
            else:
                if _RX_TDE.search(text):
                    add('tde_qpe')
                elif _RX_AGN.search(text):
                    add('agn')
                elif _RX_XRB.search(text):
                    add('xrb_wd')
                else:
                    add('bh_gr')
        else:
            add(key)

    if not out:
        if _RX_DM.search(text):
            add('dm_alp')
        elif _RX_TDE.search(text):
            add('tde_qpe')
        elif _RX_AGN.search(text):
            add('agn')
        elif _RX_XRB.search(text) or _RX_WD.search(text):
            add('xrb_wd')
        elif 'gr-qc' in cats:
            add('gw' if 'gravitational wave' in text.lower() else 'bh_gr')
        elif 'astro-ph.IM' in cats or _RX_INST.search(text):
            add('inst_ml')
        else:
            add('plasma')

    return out[:2]


def format_prompt_topic_lines() -> str:
    """Format numbered topic lines embedded into the LLM prompt template."""
    return '\n'.join(f'    {i}. {topic.label}' for i, topic in enumerate(TOPICS, start=1))
