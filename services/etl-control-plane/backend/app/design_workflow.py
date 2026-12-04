"""Three state planes: persisted graph discussion -> EtlPlan candidate -> frozen version.
The graph owns discussion/clarification only; deterministic assessment owns admissibility.
"""
from typing import TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.types import interrupt
from .design_provider import ModelFailure, ModelProposal
from .design_context import conversation_history, record_questions, record_answer
from .knowledge_contract import sanitize_knowledge_citations, tag_fingerprints


class DesignState(TypedDict, total=False):
    requirement: str
    answers: list[str]
    conversation_history: list[dict]
    questions: list[str]
    plan: dict | None
    assessment: dict | None
    status: str
    failure: dict | None
    rounds: int
    repair_count: int
    repair_history: list[dict]
    human_confirmations: list[dict]
    knowledge_citations: list[dict]
    profile_id: str | None
    model_source: dict | None
    workflow_revision: int


def build_design_graph(provider, metadata, assess, checkpointer, *, knowledge_refs=None, knowledge_fingerprints=None):
    def propose(state):
        if state.get('rounds', 0) >= 8:
            return {'status': 'failed', 'failure': {'code': 'clarification_limit'}, 'questions': []}
        next_round = state.get('rounds', 0) + 1
        citations = sanitize_knowledge_citations(state.get('knowledge_citations', []))
        if knowledge_fingerprints:
            phase = 'resume' if state.get('rounds', 0) > 0 else 'design'
            citations = [*citations, *tag_fingerprints(knowledge_fingerprints, phase=phase, round_number=next_round)]
        try:
            context = {'requirement': state['requirement'], 'answers': state.get('answers', []),
                       'conversation_history': conversation_history(state), 'metadata': metadata}
            if knowledge_refs:
                context['knowledge_references'] = knowledge_refs
            proposal = provider.propose(context)
            proposal = ModelProposal.model_validate(proposal.model_dump() if isinstance(proposal, ModelProposal) else proposal)
            return {'conversation_history': record_questions(state, proposal.questions) if proposal.questions else conversation_history(state),
                'knowledge_citations': citations,
                'plan': proposal.plan, 'questions': proposal.questions, 'rounds': next_round,
                'status': 'interrupted' if proposal.questions else 'assessing', 'failure': None}
        except ModelFailure as error:
            return {'knowledge_citations': citations, 'status': 'failed', 'failure': {'code': error.code}, 'questions': []}
        except ValueError:
            return {'knowledge_citations': citations, 'status': 'failed', 'failure': {'code': 'model_output_invalid'}, 'questions': []}

    def clarify(state):
        answer = interrupt({'questions': state['questions'], 'kind': 'missing_parameters'})
        return {'answers': [*state.get('answers', []), answer], 'questions': [],
            'workflow_revision': state.get('workflow_revision', 1) + 1,
            'conversation_history': record_answer(state, answer)}

    def gate(state):
        assessment = assess(state['plan'])
        return {'assessment': assessment, 'status': 'ready' if assessment['passed'] else 'blocked'}

    graph = StateGraph(DesignState)
    graph.add_node('propose', propose)
    graph.add_node('clarify', clarify)
    graph.add_node('gate', gate)
    graph.add_edge(START, 'propose')
    graph.add_conditional_edges('propose', lambda state: 'clarify' if state['status'] == 'interrupted' else ('gate' if state['status'] == 'assessing' else END))
    graph.add_edge('clarify', 'propose')
    graph.add_edge('gate', END)
    return graph.compile(checkpointer=checkpointer)
