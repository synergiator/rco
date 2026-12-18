# Source provenance and references

This specification condenses the final 20-section coding-agent instructions in the [original shared conversation](https://chatgpt.com/share/6b24df42-65f0-83ed-b72a-8a309bc9b245). The original text was retrieved; generic engineering boilerplate was omitted. Project-specific correctness, isolation and benchmarking constraints remain. Some clarifications (e.g. sound no-good formula, cache ancestry caveat, zero-gap handling) are explicit implementation guidance, not new measured findings.

## Primary technical references

- BulkPR-Bench: [paper](https://arxiv.org/abs/2608.02685), [repository](https://github.com/Eureka246/BulkPR-Bench-Release), [archived artifact](https://doi.org/10.5281/zenodo.21717779).
- MCon4J: [Automated Regression Unit Test Generation for Program Merges](https://arxiv.org/abs/2003.00154).
- [AST-Merging-Evaluation](https://github.com/benedikt-schesch/AST-Merging-Evaluation).
- [Git merge-tree](https://git-scm.com/docs/git-merge-tree), [worktree](https://git-scm.com/docs/git-worktree), [commit-tree](https://git-scm.com/docs/git-commit-tree).
- [OR-Tools CP-SAT](https://developers.google.com/optimization/cp/cp_solver).
- [Delta Debugging / Zeller and Hildebrandt](https://www.st.cs.uni-saarland.de/publications/details/zeller-tse-2002/).
- [Uber SubmitQueue](https://github.com/uber/submitqueue) and [GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) for comparison, not equivalent optimization objectives.

The primary benchmark paper and MCon4J paper were located during preparation. External artifacts have not been downloaded, pinned or executed in this scaffold; the implementation agent must confirm compatibility and availability. No empirical RCO benchmark results exist yet. The original conversation's numerical examples were hypothetical, not acceptance measurements.
