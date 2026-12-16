import re
from collections import Counter

import requests
from bs4 import BeautifulSoup
import spacy
import json
import os

from spacy.matcher import Matcher
from spacy.tokens import Span

import eden_policy_classifier.data.rules as rules
from spacy.util import compile_infix_regex
from spacy.language import Language

from readability import Document

from rdflib import Graph, Namespace, SKOS, RDFS

from wordfreq import zipf_frequency

import logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)

class PolicyDetector:
    logger = logging.getLogger('PolicyDetector')

    PTV_URL = 'https://raw.githubusercontent.com/EOSC-EDEN/wp2-policy-type-vocabulary/refs/heads/main/code/ptv.ttl'
    MAX_CHUNK_CHARS = 100000  # well below spaCy's default nlp.max_length

    def __init__(self, nlp_model = None, vocab_path = None):
        # vocab_path: optional local copy of ptv.ttl (reproducible, no network needed)
        self.logger.info(' ---- Initializing PolicyDetector ---- ')
        #self.nlp = spacy.load("en_core_web_md")
        if nlp_model is None or not isinstance(nlp_model, Language):
            self.nlp = spacy.load("en_core_web_lg")
        else:
            self.nlp = nlp_model
        self.policy_vocab_dict = {}
        self.policy_actions = {}
        self.action_to_activity = {}
        self._term_cache = {}

        def term_to_pattern(law_name):
            return [{"LOWER": token} for token in law_name.lower().split()]

        # Tokenizer must be configured BEFORE the vocabulary is parsed,
        # otherwise vocab terms and input texts are tokenized differently
        infixes = list(self.nlp.Defaults.infixes)

        # Remove hyphen splitting between letters/numbers
        infixes = [
            x for x in infixes
            if not any(h in x for h in ["-", "–", "—", "--", "---", "——"])
        ]

        # Compile new regex
        infix_re = compile_infix_regex(tuple(infixes))

        # Apply tokenizer change
        self.nlp.tokenizer.infix_finditer = infix_re.finditer

        self._set_actions()
        self._set_policy_vocab(vocab_path)

        # Positive list: a candidate is only accepted if it contains at least one
        # known activity/target/vocabulary word (see _is_supported_policy)
        self.domain_words = self._build_domain_words()
        self._suffixes = {s.lower() for s in rules.POLICY_SUFFIXES}
        # Exceptions that contain a domain word but are no policy (e.g. "source code")
        self.NOT_A_POLICY = [w.casefold() for w in rules.NOT_A_POLICY]
        # Candidates rejected by the positive list, for reviewing missing words
        self.rejected_candidates = Counter()

        self.policy_matcher = Matcher(self.nlp.vocab)
        for pattern in rules.policy_patterns:
            self.policy_matcher.add(
                pattern["id"],
                [pattern["pattern"]]
            )

        # Rulers are only added once, so the same nlp object can be reused
        # for several PolicyDetector instances without name clashes
        if "org_ruler" in self.nlp.pipe_names:
            return

        org_ruler = self.nlp.add_pipe("entity_ruler", before='ner', config={"overwrite_ents": True, "validate": True},
                                      name="org_ruler")
        org_acronym_ruler = self.nlp.add_pipe("entity_ruler", before='ner',
                                              config={"overwrite_ents": False, "validate": True},
                                              name="org_acronym_ruler")
        '''policy_ruler = self.nlp.add_pipe("entity_ruler", before='ner',
                                         config={"overwrite_ents": False, "validate": True},
                                         name="policy_ruler")
        self.nlp.add_pipe("remove_bad_policy_matches", after="policy_ruler")'''

        org_list = self._load_org_names()
        org_patterns = [{"label": "ORG", "pattern": term_to_pattern(org)} for org in org_list]
        # build a new list instead of extending the module-level rules.org_patterns
        # (which would grow with every new instance)
        all_org_patterns = list(rules.org_patterns) + org_patterns

        #policy_ruler.add_patterns(rules.policy_patterns)
        org_ruler.add_patterns(all_org_patterns)
        org_acronym_ruler.add_patterns([rules.uppercase_org_acronym])

    def _match_policies(self, doc):
        matches  = self.policy_matcher(doc)
        policy_spans = [
            Span(
                doc,
                start,
                end,
                span_id=match_id
            )
            for match_id, start, end in matches
        ]
        doc.spans["policies"] = self._remove_bad_policy_matches(policy_spans)

    @staticmethod
    def _normalize(text):
        # "Terms & Conditions" -> "terms and conditions"
        return re.sub(r"\s+", " ", text.lower().replace("&", " and ")).strip()

    def _build_domain_words(self):
        # all words that count as a meaningful policy descriptor:
        # activities.json, POLICY_TARGETS, words of the PTV labels and DESCRIPTOR_WHITELIST
        suffixes = {s.lower() for s in rules.POLICY_SUFFIXES}
        words = set()
        sources = (list(self.policy_actions.keys())
                   + [rec.get("action", "") for rec in self.policy_actions.values()]
                   + list(rules.POLICY_TARGETS)
                   + list(self.policy_vocab_dict.keys())
                   + list(getattr(rules, "DESCRIPTOR_WHITELIST", [])))
        for phrase in sources:
            for w in re.findall(r"[\w\-]+", phrase.lower()):
                if w not in rules.STOP_WORDS and w not in suffixes:
                    words.add(w)
        return words

    def _is_domain_word(self, token):
        return token.lower_ in self.domain_words or token.lemma_.lower() in self.domain_words

    def _is_suffix(self, token):
        return token.lower_ in self._suffixes

    def _content_tokens(self, span):
        return [t for t in span
                if not t.is_punct and t.lower_ not in rules.STOP_WORDS and t.lower_ != '&']

    def _trim_leading_modifiers(self, span):
        # removes leading words that carry no policy meaning (determiners, "new",
        # "following", names ...): "our new data policy" -> "data policy"
        start = span.start
        while start < span.end and not (
                self._is_domain_word(span.doc[start]) or self._is_suffix(span.doc[start])
        ):
            start += 1
        if start == span.start:
            return span
        return Span(span.doc, start, span.end, label=span.label, span_id=span.id)

    def _is_too_short(self, span):
        # a policy term needs at least a descriptor and a suffix
        return len([token for token in span if not token.is_punct]) < 2

    def _is_supported_policy(self, span):
        # Positive list check. A candidate is accepted if
        #  1. it is a label of the PTV vocabulary ("terms and conditions", "code of conduct"), or
        #  2. it consists only of policy suffixes ("terms and conditions", "rules and regulations"), or
        #  3. at least one descriptor is a known activity/target/vocabulary word
        #     ("data policy", "terms of use", "deposit agreement")
        if self._normalize(span.text) in self.policy_vocab_dict:
            return True
        content = self._content_tokens(span)
        descriptors = [t for t in content if not self._is_suffix(t)]
        if not descriptors:
            return len(content) >= 2
        return any(self._is_domain_word(t) for t in descriptors)

    def _trim_descriptor_span(self, span):
        descriptor_rules = {
            "3_suffix_of_descriptor",
            "4_suffix_and_suffix_of_descriptor",
            "5_suffix_and_suffix_of_descriptor_and_descriptor",
        }

        if span.id_ not in descriptor_rules:
            return span

        end = span.end

        while end > span.start and span.doc[end - 1].pos_ not in ["NOUN", "PROPN"]:
            end -= 1

        if end == span.start:
            return None

        if end != span.end:
            return Span(
                span.doc,
                span.start,
                end,
                label=span.label,
                span_id=span.id,
            )

        return span

    def _remove_bad_policy_matches(self, policy_spans):

        bad_spans = []
        corrected_spans = []
        rejected_spans = []

        for original_span in policy_spans:
            span = original_span
            tokens = [token for token in span if not token.is_punct]

            # 1. Empty spans
            if not tokens:
                bad_spans.append(original_span)
                continue

            # 2. Starts or ends with a conjunction
            if tokens[0].pos_ == "CCONJ" or tokens[-1].pos_ == "CCONJ":
                bad_spans.append(original_span)
                continue

            # 3. Known exceptions (contain a domain word, but are no policy)
            if any(
                    word in span.text.casefold()
                    for word in self.NOT_A_POLICY
            ):
                bad_spans.append(original_span)
                continue

            # 4. Three tokens with conjunction in the middle
            if (
                    len(tokens) == 3
                    and tokens[1].pos_ == "CCONJ"
                    and tokens[0].text.lower() not in rules.POLICY_SUFFIXES
                    and tokens[2].text.lower() not in rules.POLICY_SUFFIXES
            ):
                bad_spans.append(original_span)
                continue

            # 5. Trim descriptor spans
            span = self._trim_descriptor_span(span)

            if span is None:
                bad_spans.append(original_span)
                continue

            # 6. Strip leading words without policy meaning AFTER trimming
            span = self._trim_leading_modifiers(span)

            # 7. Positive list: needs a known descriptor (or is a vocab term / suffix pair).
            #    Rejections are only "no evidence", NOT evidence against -> they are
            #    not added to bad_spans and do not remove overlapping candidates
            if self._is_too_short(span) or not self._is_supported_policy(span):
                rejected_spans.append(original_span)
                continue

            corrected_spans.append(span)

        # 8. Remove all spans overlapping a bad span
        filtered_spans = [
            span
            for span in corrected_spans
            if not any(
                min(span.end, bad.end) - max(span.start, bad.start) > 1
                for bad in bad_spans
            )
        ]

        # 9. Keep longest non-overlapping spans
        result = spacy.util.filter_spans(filtered_spans)

        # log rejected candidates for review, unless they are part of an accepted term
        # (e.g. "cookie policy" inside "privacy and cookie policy")
        for rej in rejected_spans:
            if not any(rej.start < acc.end and acc.start < rej.end for acc in result):
                self.rejected_candidates[self._normalize(rej.text)] += 1

        return result

    def _set_policy_vocab(self, vocab_path = None):
        #loads policy terms from the PTV vocab (local file if given, otherwise from GitHub)
        policy_dict = {}
        g = Graph()
        if vocab_path:
            g.parse(vocab_path, format="turtle")
        else:
            r = requests.get(self.PTV_URL, timeout=30)
            r.raise_for_status()
            g.parse(data=r.text, format="turtle")
        PTV = Namespace("https://w3id.org/ptv/")
        target_class = PTV.Policy
        subclasses = set(g.transitive_subjects(RDFS.subClassOf, target_class))
        for sc in subclasses:
            id = str(sc)
            labels = [str(l) for l in g.objects(subject=sc, predicate=SKOS.altLabel)]
            pref_label = g.value(subject=sc, predicate=SKOS.prefLabel)
            if pref_label is not None:  # avoid a vocabulary entry called "None"
                labels.append(str(pref_label))
            for label in labels:
                suf, act, tar = self._get_policy_components(label)
                policy_doc = self._vector_doc(label)
                policy_dict[label.lower()] = {'id':id , 'label':label,'suffix':suf, 'actions': act, 'targets':tar, 'doc':policy_doc,
                                              'has_vectors': self._has_vectors(policy_doc)}
        # sorted -> deterministic iteration order (sets of URIRefs are ordered randomly per process)
        self.policy_vocab_dict = dict(sorted(policy_dict.items()))
        return self.policy_vocab_dict

    def _vector_doc(self, text):
        # Similarity only needs the static word vectors, which are available
        # after tokenization. Running the full pipeline (parser, NER, rulers) is not needed.
        return self.nlp.make_doc(text)

    def _has_vectors(self, doc):
        # True if every content word has a word vector. Words without a vector
        # (e.g. "redeposition", "take-down") are zero vectors: "take-down policy"
        # would then be treated like "policy" and match almost anything.
        return all(
            t.has_vector
            for t in doc
            if not t.is_punct and t.lower_ not in rules.STOP_WORDS
        )

    def _load_org_names(self):
        # load a list of org names found at re3data
        org_list = []
        par_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        org_path = os.path.join(par_path, "data", "re3data_names.json")
        with open(org_path, encoding="utf-8") as f:
            org_list = json.load(f)
        return org_list

    def _get_span_frequency(self, span):
        tokens = [token for token in span if not token.is_punct]

        if not tokens:
            return None

        return sum(
            zipf_frequency(token.lemma_.lower(), "en")
            for token in tokens
        ) / len(tokens)

    def _set_actions(self):
        par_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        act_path = os.path.join(par_path, "data", "activities.json")
        with open(act_path, encoding="utf-8") as f:
            self.policy_actions = json.load(f)
        # action -> activity, e.g. "deposit" -> "depositing".
        # Taken from the entry whose key IS the activity form, otherwise the first entry seen.
        # (Looking up the action as a key gives wrong results, e.g. "brand" -> "identifying")
        self.action_to_activity = {}
        for key, rec in self.policy_actions.items():
            action = rec.get("action")
            activity = (rec.get("activity") or "").strip()
            if not action or not activity or activity == "nan":
                continue
            if action not in self.action_to_activity or key == activity:
                self.action_to_activity[action] = activity

    def _lookup_action(self, word):
        # exact word first, then singular form ("services" -> "service")
        # NOTE: str.strip('s') would also remove a LEADING s ("services" -> "ervice")
        rec = self.policy_actions.get(word)
        if rec is None and word.endswith('s'):
            rec = self.policy_actions.get(word[:-1])
        return rec

    def _get_policy_components(self, term):
        # returns (suffix, action, target)
        # e.g. data management policy => (policy, manage, data)
        actions = []
        suffix = []
        targets = []
        # words only, so that punctuation ("policy," / "(data") does not break the lookup
        for t in re.findall(r"[\w\-]+", term.lower()):
            if t not in rules.STOP_WORDS:
                action_rec = self._lookup_action(t)
                if action_rec:
                    actions.append(action_rec.get("action"))
                if t in rules.POLICY_SUFFIXES: # plural forms also are in POLICY_SUFFIXES list
                    suffix.append(t)
                if t in rules.POLICY_TARGETS:
                    targets.append(t)
            #print(suffix, actions, targets)

        return suffix, actions, targets

    def _get_best_policy_term(self, term, treshold = 80):
        # the same term often occurs in many documents -> cache the result
        cache_key = (term.lower(), treshold)
        if cache_key not in self._term_cache:
            self._term_cache[cache_key] = self._compute_best_policy_term(term, treshold)
        return self._term_cache[cache_key]

    def _compute_best_policy_term(self, term, treshold = 80):
        #print('TERM: ',term)

        # exact match with a vocabulary label always wins
        # (previously ties at score 100 were decided by random iteration order)
        exact = self.policy_vocab_dict.get(self._normalize(term))

        candidates = []
        generic_candidates = []
        generic_suff_doc = None
        act_suff_doc = None
        term_doc = self._vector_doc(term)
        t_activity = None
        t_suff, t_action, t_target = self._get_policy_components(term)
        # 'manage' is too generic; remove ALL occurrences (list.remove only removes the first)
        t_action = [a for a in t_action if a != 'manage']
        if exact:
            return {'id': exact['id'], 'term': term.lower(), 'score': 100.0, 'activity': t_action}
        if t_action:
            t_activity = self.action_to_activity.get(t_action[-1])
        # without a suffix there is nothing to combine (e.g. punctuation-only edge cases)
        suffix_word = t_suff[0] if t_suff else 'policy'
        if t_activity:
            act_suff_doc = self._vector_doc(t_activity + ' ' + suffix_word)
            generic_suff_doc = self._vector_doc(t_activity + ' policy')
        elif t_target:
            act_suff_doc = self._vector_doc(t_target[0] + ' ' + suffix_word)

        def sim(doc, policy_doc):
            # similarity is only meaningful if both sides have vectors for all content words
            if doc is None or not self._has_vectors(doc):
                return 0
            return doc.similarity(policy_doc) * 100

        for policy, policy_record in self.policy_vocab_dict.items():
            semantic_score = 0
            generic_match = False
            if not policy_record.get('has_vectors'):
                continue  # can only be matched exactly (see above)
            policy_doc = policy_record.get('doc')
            if len(term_doc) > 1 and (t_action or t_target) and t_suff:
                semantic_score = sim(term_doc, policy_doc)
                #fallsback just take first action and suffix
                if semantic_score <= treshold and t_suff and t_action:
                    semantic_score = max(semantic_score, sim(act_suff_doc, policy_doc))
                #fallback2: take action+ policy term
                if semantic_score <= treshold and t_action and generic_suff_doc is not None:
                    semantic_score = max(semantic_score, sim(generic_suff_doc, policy_doc))
                    generic_match = True

            term_id = policy_record.get('id')

            if semantic_score > treshold:
                if generic_match:
                    generic_candidates.append(
                    {'id': term_id ,'term':policy, 'score': semantic_score, 'activity': t_action}
                )
                else:
                    candidates.append(
                        {'id': term_id ,'term':policy, 'score': semantic_score, 'activity': t_action}
                    )

        if not candidates:
            candidates = generic_candidates
        if candidates:
            candidates = [c for c in candidates if c.get('score') >= treshold]
            # ties are broken alphabetically -> same result on every run
            candidates.sort(key=lambda x: (-x.get('score'), x.get('term')))
        else:
            candidates = [{'id': 'owl:Nothing', 'term': 'unknown', 'score': 0, 'activity':t_action}]

        return candidates[0]

    def get_rejected_candidates(self, n = 50):
        # most frequent candidates rejected by the positive list (since the detector was created).
        # Review them: meaningful descriptor words go into rules.DESCRIPTOR_WHITELIST
        return self.rejected_candidates.most_common(n)

    def _html_to_text(self, html):
        raw_soup = BeautifulSoup(html.replace('\n', ', '), 'html.parser')
        for tag in raw_soup(["script", "style", "noscript"]):
            tag.decompose()
        raw_headings = [h.get_text(strip=True).lower().capitalize()
                        for h in raw_soup.find_all(["h1", "h2", "h3", "h4"])]
        raw_headings = [h for h in raw_headings if h]
        title_tag = raw_soup.find('title')
        raw_title = title_tag.get_text(strip=True).lower().capitalize() if title_tag else ''

        # boilerplate detection; fall back to the full page text if readability fails or returns nothing
        try:
            boiler_html = Document(html).summary(html_partial=True).replace('\n', ', ')
            boiler_html = re.sub(r"\s+", " ", boiler_html)
            boiler_text = BeautifulSoup(boiler_html, 'html.parser').get_text('; ')
        except Exception as e:
            self.logger.warning(f'readability failed: {e}')
            boiler_text = ''
        if not boiler_text.strip():
            boiler_text = raw_soup.get_text('; ')

        # a little boost for title and headings; the body text is ALWAYS used
        # (previously the raw HTML was used when a page had no headings)
        parts = []
        if raw_title:
            parts.append(raw_title)
        if raw_headings:
            parts.append(', '.join(raw_headings))
        parts.append(boiler_text)
        doc_text = '. '.join(parts)

        # Final cleaning ('&' is kept: the patterns match "terms & conditions")
        doc_text = doc_text.replace('|',' ,')
        doc_text = re.sub(r"[^\w\s.,;:!?()&\-/'\"]", " ", doc_text)
        doc_text = re.sub(r"\s+", " ", doc_text)
        return doc_text.strip()

    def _chunk_text(self, text):
        # splits long texts at sentence ends (or whitespace) into chunks of at most MAX_CHUNK_CHARS
        max_len = self.MAX_CHUNK_CHARS
        while len(text) > max_len:
            cut = text.rfind('. ', 0, max_len)
            if cut <= 0:
                cut = text.rfind(' ', 0, max_len)
            if cut <= 0:
                cut = max_len - 1
            yield text[:cut + 1]
            text = text[cut + 1:]
        if text.strip():
            yield text

    #classify
    def classify(self, text, include_nothing = True):
        #include_nothing : if set to True => would also include results which cannot be mapped to the policy vocabulary
        doc_text = str(text)
        #check if is html:
        if re.search(r"</?[a-z][^>]*>", doc_text, re.I):
            doc_text = self._html_to_text(doc_text)

        #match policy terms
        # long texts (e.g. PDFs) are processed in chunks to stay below nlp.max_length
        policy_ents = {}
        span_frequency ={}
        for nlp_doc in self.nlp.pipe(self._chunk_text(doc_text)):
            self._match_policies(nlp_doc)
            for policy_span in nlp_doc.spans["policies"]:
                if len(policy_span) >= 2:
                    key = policy_span.text.lower()
                    policy_ents[key] = policy_ents.get(key, 0) + 1
                    span_frequency[key] = self._get_span_frequency(policy_span)

        #count detected policy entities
        policy_ents = {k: v for k, v in sorted(policy_ents.items(), key=lambda item: item[1],reverse=True)}
        detected_policies = {}

        #classify
        for policy_name, policy_count in policy_ents.items():
            policy_rec = self._get_best_policy_term(policy_name)
            policy_id = policy_rec.get('id')
            policy_score = policy_rec.get('score')
            policy_act = policy_rec.get('activity')
            classified_policy = {
                'term': policy_name,
                #'id': policy_id,
                'score': policy_score,
                'count': policy_count,
                'activity': policy_act,
                'frequency_score': span_frequency[policy_name]
            }
            if policy_id not in detected_policies:
                #suffix, actions, targets = self._get_policy_components(policy_name)
                detected_policies[policy_id] = {
                    'count': policy_count,
                    'entities': [classified_policy]
                }
            else:
                detected_policies[policy_id]['count'] += policy_count
                detected_policies[policy_id]['entities'].append(classified_policy)
        #sort for final output
        #print(json.dumps(detected_policies, indent=4))

        '''detected_policies = dict(
            sorted(detected_policies.items(), key=lambda item: item[1]['count'], reverse=True)
        )'''

        # we don't need this in the output
        detected_policies = dict(
            sorted(
                (
                    (key, value)
                    for key, value in detected_policies.items()
                    if include_nothing or key != "owl:Nothing"
                ),
                key=lambda item: item[1]["count"],
                reverse=True
            )
        )

        return detected_policies

#d = PolicyDetector()
#cl = d.classify("We encourage depositors who have restricted access dataset to include a Data Access Protocol (e.g. with this template from DANS) with their dataset. If this is available it provides you with detailed information about the reuse conditions a depositors applies.")
#cl = d.classify('The museum has a deposit policy and a processing addendum and a licence for reuse and a Mission Statement and a Collection development policy and a Exit scenario plan as well as a Emulation and rendering policy')
#cl = d.classify("we have another rule for ongoing solutions ongoing  and some terms of article and a policy for data management and several licences in the data stations and we are using specific software licences")
#cl = d.classify("Termination of this agreement does not affect any prior valid agreements made by either party with third parties. If any term of this agreement is held by a court of competent jurisdiction to be invalid or unenforceable, then this agreement, including all of the remaining terms, will remain in full force and effect as if such invalid or unenforceable term had never been included.")
#res = requests.get("https://arche.acdh.oeaw.ac.at/browser/terms-of-use")
#cl = d.classify(res.text)
#cl = d.classify("The following terms and conditions apply to the use of resources and services provided by ARCHE. Rules for acquisition, Terms of Use, ARCHE. Main navigation, Mobile Navigation, User account menu, Terms of Use, , 1. Definitions ,, , 2. Deposition of Resources ")
#print(cl)