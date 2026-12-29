"""Custom exceptions for the semantic code search system.

This module defines a hierarchy of exceptions for better error categorization
and handling throughout the codebase.

Exception Hierarchy:
    CodeSearchError (base)
    ├── IndexError - Index operations (create, load, save)
    ├── SearchError - Search operations (query, filter)
    ├── ModelLoadError - Embedding model loading
    ├── VRAMExhaustedError - GPU memory issues
    ├── ConfigurationError - Invalid configuration
    └── DimensionMismatchError - Embedder/index dimension incompatibility
"""


class CodeSearchError(Exception):
    """Base exception for all code search operations.

    All custom exceptions in this package inherit from this class,
    allowing callers to catch all code search errors with a single
    except clause if desired.

    Example:
        try:
            result = searcher.search(query)
        except CodeSearchError as e:
            logger.error(f"Search operation failed: {e}")
    """

    pass


class IndexError(CodeSearchError):
    """Exception raised for index-related errors.

    Raised when index operations fail, such as:
    - Creating an index with invalid parameters
    - Loading a corrupted or incompatible index
    - Saving an index to an invalid location

    Note:
        This shadows the built-in IndexError. Import as SearchIndexError
        if you need both: `from search.exceptions import IndexError as SearchIndexError`
    """

    pass


class SearchError(CodeSearchError):
    """Exception raised for search operation failures.

    Raised when search queries fail, such as:
    - Query dimension mismatch
    - Empty results when results expected
    - Filter validation errors
    """

    pass


class SymbolNotFoundError(SearchError):
    """No symbol has the name that was asked for.

    Attributes:
        symbol_name: The name as asked.
        candidates: chunk_ids of near symbols the caller can pick from; may be
            empty. They are never answered about on the caller's behalf.
    """

    def __init__(self, symbol_name: str, candidates: list[str] | None = None) -> None:
        super().__init__(f"Symbol not found: {symbol_name}")
        self.symbol_name = symbol_name
        self.candidates = list(candidates or [])


class AmbiguousSymbolError(SearchError):
    """Several symbols have the name that was asked for.

    Attributes:
        symbol_name: The name as asked.
        candidates: chunk_ids of the first few symbols with that name.
        match_count: How many symbols have that name.
    """

    def __init__(
        self, symbol_name: str, candidates: list[str], match_count: int
    ) -> None:
        super().__init__(f"{match_count} symbols have the name: {symbol_name}")
        self.symbol_name = symbol_name
        self.candidates = list(candidates)
        self.match_count = match_count


class ModelLoadError(CodeSearchError):
    """Exception raised when embedding model loading fails.

    Raised when:
    - Model files are missing or corrupted
    - Model requires more VRAM than available
    - HuggingFace authentication fails
    - Model is incompatible with current configuration
    """

    pass


class VRAMExhaustedError(CodeSearchError):
    """Exception raised when GPU memory is insufficient.

    Raised when:
    - Model requires more VRAM than available
    - Batch size exceeds GPU memory capacity
    - Memory fragmentation prevents allocation

    Attributes:
        required_gb: Estimated VRAM required (if known)
        available_gb: Available VRAM when error occurred (if known)
    """

    def __init__(
        self,
        message: str,
        required_gb: float | None = None,
        available_gb: float | None = None,
    ):
        super().__init__(message)
        self.required_gb = required_gb
        self.available_gb = available_gb


class ConfigurationError(CodeSearchError):
    """Exception raised for configuration errors.

    Raised when:
    - Required configuration values are missing
    - Configuration values are invalid
    - Configuration file is malformed
    """

    pass


class DimensionMismatchError(ConfigurationError):
    """Exception raised when embedder and index dimensions don't match.

    This typically occurs when:
    - Model routing selects a different model than what was indexed
    - The per-model index directory lookup returns wrong directory
    - Manual model switching without reindexing

    Attributes:
        embedder_dim: Dimension of the current embedder
        index_dim: Dimension of the stored index
        embedder_model: Name of the current embedding model
        index_model: Name of the model used to create the index
    """

    def __init__(
        self,
        message: str,
        embedder_dim: int | None = None,
        index_dim: int | None = None,
        embedder_model: str | None = None,
        index_model: str | None = None,
    ):
        super().__init__(message)
        self.embedder_dim = embedder_dim
        self.index_dim = index_dim
        self.embedder_model = embedder_model
        self.index_model = index_model

    def to_response(self) -> dict:
        """Return the MCP error envelope for this exception.

        Used by :func:`mcp_server.tools.responses.dimension_mismatch`.
        Key names are part of the MCP client contract — do not rename them.
        """
        return {
            "error": "Dimension mismatch",
            "message": str(self),
            "recovery_suggestion": (
                f"Run index_directory with force_reindex=True to rebuild "
                f"the index for model {self.embedder_model}"
            ),
            "embedder_dimension": self.embedder_dim,
            "index_dimension": self.index_dim,
        }
