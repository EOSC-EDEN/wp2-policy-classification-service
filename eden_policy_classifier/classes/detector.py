import math
import re

import requests
from bs4 import BeautifulSoup
import spacy
import json
import os

from jsonschema.exceptions import best_match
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

    def __init__(self, nlp_model = None):
        self.logger.info(' ---- Initializing PolicyDetector ---- ')
        #self.nlp = spacy.load("en_core_web_md")
        if nlp_model is None or not isinstance(nlp_model, Language):
            self.nlp = spacy.load("en_core_web_lg")
        else:
            self.nlp = nlp_model
        self.policy_vocab_dict = {}
        self.policy_actions = {}
        self._set_actions()
        self._set_policy_vocab()

        def term_to_pattern(law_name):
            return [{"LOWER": token} for token in law_name.lower().split()]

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

        self.POLICY_BLACKLIST = ["depositing code", "computer code", "source code", "software licence", "due notice", "http status code","ontology term", "technical term", "employment contract"]
        self.ADJECTIVE_BLACKLIST =[
            'actual', 'aforementioned', 'appropriate', 'available',
            'common',
            'different',
            'existing',
            'following','full',
            'mutual',
            'new',
            'open', 'old',
            'prior',
            'related', 'remaining', 'restrictive',
            'same', 'separate', 'several', 'similar', 'standardised','such',
            'unenforceable',
            'valid'
        ]


        org_ruler = self.nlp.add_pipe("entity_ruler", before='ner', config={"overwrite_ents": True, "validate": True},
                                      name="org_ruler")
        org_acronym_ruler = self.nlp.add_pipe("entity_ruler", before='ner',
                                              config={"overwrite_ents": False, "validate": True},
                                              name="org_acronym_ruler")
        '''policy_ruler = self.nlp.add_pipe("entity_ruler", before='ner',
                                         config={"overwrite_ents": False, "validate": True},
                                         name="policy_ruler")
        self.nlp.add_pipe("remove_bad_policy_matches", after="policy_ruler")'''

        self.policy_matcher = Matcher(self.nlp.vocab)
        for pattern in rules.policy_patterns:
            self.policy_matcher.add(
                pattern["id"],
                [pattern["pattern"]]
            )

        org_list = self._load_org_names()
        org_patterns = [{"label": "ORG", "pattern": term_to_pattern(org)} for org in org_list]
        rules.org_patterns.extend(org_patterns)

        #policy_ruler.add_patterns(rules.policy_patterns)
        org_ruler.add_patterns(rules.org_patterns)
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
        doc.spans["policies"] = policy_spans
        doc.spans["policies"] = self._remove_bad_policy_matches(policy_spans)

    def _is_bad_adjective_match(self, span):
        tokens = [token for token in span if not token.is_punct]

        return (
                len(tokens) == 2
                and tokens[0].text.casefold() in {
                    word.casefold()
                    for word in self.ADJECTIVE_BLACKLIST
                }
        )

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

            # 3. Blacklist
            if any(
                    word.casefold() in span.text.casefold()
                    for word in self.POLICY_BLACKLIST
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

            # 6. Check adjective blacklist AFTER trimming
            if self._is_bad_adjective_match(span):
                bad_spans.append(original_span)
                continue

            corrected_spans.append(span)

        # 7. Remove all spans overlapping a bad span
        filtered_spans = [
            span
            for span in corrected_spans
            if not any(
                min(span.end, bad.end) - max(span.start, bad.start) > 1
                for bad in bad_spans
            )
        ]

        # 8. Keep longest non-overlapping spans
        return spacy.util.filter_spans(filtered_spans)

    def _set_policy_vocab(self):
        #loads policy terms from the PTV vocab
        policy_vocab_ns = "https://w3id.org/ptv/"
        policy_vocab_uri = 'https://raw.githubusercontent.com/EOSC-EDEN/wp2-policy-type-vocabulary/refs/heads/main/code/ptv.ttl'
        policy_dict = {}
        r = requests.get(policy_vocab_uri)
        g = Graph()
        g.parse(data=r.text, format="turtle")
        PTV = Namespace("https://w3id.org/ptv/")
        target_class = PTV.Policy
        subclasses = set(g.transitive_subjects(RDFS.subClassOf, target_class))
        for sc in subclasses:
            label = g.value(subject=sc, predicate=SKOS.prefLabel)
            label = str(label)
            id = str(sc)

            altlabels = list(
                g.objects(subject=sc, predicate=SKOS.altLabel)
            )
            if altlabels:
                for altl in altlabels:
                    suf, act, tar = self._get_policy_components(altl)
                    policy_doc = self.nlp(str(altl))
                    policy_dict[altl.lower()] = {'id':id , 'label': altl, 'suffix':suf, 'actions': act, 'targets':tar, 'doc':policy_doc}
            suf, act, tar = self._get_policy_components(label)
            policy_doc = self.nlp(str(label))
            policy_dict[label.lower()] =  {'id':id , 'label':label,'suffix':suf, 'actions': act, 'targets':tar, 'doc':policy_doc}
        self.policy_vocab_dict = policy_dict
        return policy_dict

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

    def _get_policy_components(self, term):
        # returns (suffix, action, target)
        # e.g. data management policy => (policy, manage, data)
        actions = []
        suffix = []
        targets = []
        for t in term.lower().split():
            #print(term.lower().split())
            if t not in rules.STOP_WORDS:
                if t in self.policy_actions or t.strip('s') in self.policy_actions:
                    action_rec = self.policy_actions.get(t) or self.policy_actions.get(t.strip('s'))
                    action = action_rec.get("action")
                    actions.append(action)
                if t in rules.POLICY_SUFFIXES: # plural forms also are in POLICY_SUFFIXES list
                    suffix.append(t)
                if t in rules.POLICY_TARGETS:
                    targets.append(t)
            #print(suffix, actions, targets)

        return suffix, actions, targets

    def _get_best_policy_term(self, term, treshold = 80):
        #print('TERM: ',term)

        candidates = []
        generic_candidates = []
        generic_suff_doc = None
        term_doc = self.nlp(term)
        t_activity = None
        t_suff, t_action, t_target = self._get_policy_components(term)
        if 'manage' in t_action:
            t_action.remove('manage')
        if t_action:
            t_activity = self.policy_actions.get(t_action[-1]).get("activity")
        if t_activity:
            act_suff_doc = self.nlp(t_activity + ' ' + t_suff[0])
            generic_suff_doc = self.nlp(t_activity + ' policy')
        elif t_target:
            act_suff_doc = self.nlp(t_target[0] + ' ' + t_suff[0])
        else:
            act_suff_doc = None

        for policy, policy_record in self.policy_vocab_dict.items():
            semantic_score = 0
            treshold_add = 0
            if term.lower() == policy or (len(term_doc) > 1 and (t_action or t_target) and t_suff):
                generic_match = False
                semantic_score = (
                    term_doc.similarity(policy_record.get('doc')) * 100
                )
                #fallsback just take first action and suffix
                if semantic_score <= treshold and t_suff and t_action:
                    semantic_score = max(
                        (term_doc.similarity(policy_record.get('doc')) * 100),
                        (act_suff_doc.similarity(policy_record.get('doc')) * 100)
                    )
                #fallback2: take action+ policy term
                if semantic_score <= treshold and t_action:
                    semantic_score = max(
                        (term_doc.similarity(policy_record.get('doc')) * 100),
                        (generic_suff_doc.similarity(policy_record.get('doc')) * 100)
                    )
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
            candidates.sort(
                key=lambda x: x.get('score'),
                reverse=True
            )
        else:
            candidates = [{'id': 'owl:Nothing', 'term': 'unknown', 'score': 0, 'activity':t_action}]

        return candidates[0]

    #classify
    def classify(self, text, include_nothing = True):
        #include_nothing : if set to True => would also include results which cannot be mapped to the policy vocabulary
        doc_headings = []
        doc_text = str(text)
        #check if is html:
        if re.search(r"</?[a-z][^>]*>", doc_text, re.I):
            web_doc = Document(doc_text) # boiler plate detection
            boiler_html = web_doc.summary(html_partial=True).replace('\n', ', ')
            raw_html = doc_text.replace('\n', ', ')
            raw_soup = BeautifulSoup(raw_html, 'html.parser')
            boiler_html = re.sub(r"\s+", " ", boiler_html)
            boiler_soup = BeautifulSoup(boiler_html, 'html.parser')
            raw_headings = [h.get_text(strip=True).lower().capitalize() for h in raw_soup.find_all(["h1", "h2", "h3", "h4"])]
            raw_title = raw_soup.find('title').get_text(strip=True).lower().capitalize()

            boiler_text = boiler_soup.get_text('; ')
            if raw_headings:# a little boost for headings
                doc_text = raw_title+'. '+', '.join(raw_headings)+'. '+boiler_text
            #print('TITLE: ',raw_title, raw_headings)
            # Final cleaning
            doc_text = doc_text.replace('|',' ,')
            doc_text  = re.sub(r"[^\w\s.,;:!?()\-/'\"]", " ", doc_text)
            doc_text = re.sub(r"\s+", " ", doc_text)
            #print(doc_text[:400])
        nlp_doc = self.nlp(doc_text)

        #match policy terms
        policy_ents = {}
        span_frequency ={}
        self._match_policies(nlp_doc)
        for policy_span in nlp_doc.spans["policies"]:
            if len(policy_span) >= 2:
                if policy_span.text.lower() not in policy_ents:
                    policy_ents[policy_span.text.lower()] = 1
                else:
                    policy_ents[policy_span.text.lower()] += 1
                span_frequency[policy_span.text.lower()] = self._get_span_frequency(policy_span)


        '''policy_ents = {}
        for ent in nlp_doc.ents:
            if ent.label_=='POLICY' and len(ent) >= 2:
                if ent.text.lower() not in policy_ents:
                    policy_ents[ent.text.lower()] = 1
                else:
                    policy_ents[ent.text.lower()] += 1'''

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