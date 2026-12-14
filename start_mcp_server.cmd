@echo off
setlocal EnableDelayedExpansion
REM MCP Server Launcher - Interactive menu for double-click usage
title Claude Context MCP Server Launcher

REM Get the current directory where the batch file is located
set "PROJECT_DIR=%~dp0"
if "%PROJECT_DIR:~-1%"=="\" set "PROJECT_DIR=%PROJECT_DIR:~0,-1%"
pushd "%PROJECT_DIR%" || (
    echo [ERROR] Failed to change to project directory
    exit /b 1
)

REM Check prerequisites first
if not exist ".venv" (
    echo [ERROR] Virtual environment not found. Run install-windows.cmd first.
    echo [DEBUG] Current directory: %CD%
    echo [DEBUG] Looking for: %CD%\.venv
    echo.
    echo Press any key to exit...
    pause >nul
    exit /b 1
)

if not exist "mcp_server\server.py" (
    echo [ERROR] MCP server script not found: mcp_server\server.py
    echo [DEBUG] Current directory: %CD%
    echo [DEBUG] Looking for: %CD%\mcp_server\server.py
    echo [DEBUG] NOTE: Using low-level MCP SDK implementation
    echo.
    echo Press any key to exit...
    pause >nul
    exit /b 1
)

:start
REM If no arguments, show interactive menu
if "%~1"=="" (
    echo.
    echo === Claude Context MCP Server Launcher ===
    echo.
    REM Display system status
    call :show_system_status

    echo What would you like to do?
    echo.
    echo   1. Quick Start Server
    echo   2. Installation ^& Setup
    echo   3. Search Configuration
    echo   4. Project Management
    echo   5. Developer Options
    echo   6. Help ^& Documentation
    echo   M. Quick Model Switch ^(single-model selection^)
    echo   F. Configure Output Format
    echo   V. Toggle RAM Fallback
    echo   X. Release Resources
    echo   0. Exit
    echo.

    REM Ensure we have a valid choice
    set "choice="
    set /p choice="Select option (0-6, M, F, V, X): "

    REM Handle empty input or Ctrl+C gracefully
    if not defined choice (
        cls
        goto start
    )
    if "!choice!"=="" (
        cls
        goto start
    )

    if "!choice!"=="1" goto start_server_http
    if "!choice!"=="2" goto installation_menu
    if "!choice!"=="3" goto search_config_menu
    if "!choice!"=="4" goto project_management_menu
    if "!choice!"=="5" goto advanced_menu
    if "!choice!"=="6" goto show_help
    if /i "!choice!"=="M" goto quick_model_switch
    if /i "!choice!"=="m" goto quick_model_switch
    if /i "!choice!"=="F" goto configure_output_format
    if /i "!choice!"=="f" goto configure_output_format
    if /i "!choice!"=="V" goto toggle_shared_memory
    if /i "!choice!"=="v" goto toggle_shared_memory
    if /i "!choice!"=="X" goto release_resources
    if /i "!choice!"=="x" goto release_resources
    if "!choice!"=="0" goto exit_cleanly

    echo [ERROR] Invalid choice: "%choice%". Please select 0-6, M, F, V, or X.
    echo.
    echo Press any key to try again...
    pause >nul
    cls
    goto start
)

REM Handle command line arguments
if "%~1"=="--help" goto show_help
if "%~1"=="--debug" goto debug_mode
goto start_server

:start_server
echo.
echo === MCP Server Transport Selection ===
echo.
echo Select transport mode:
echo.
echo   1. stdio Transport ^(Default - for Claude Code MCP^)
echo   2. StreamableHTTP Transport - Single Server ^(port 8765^)
echo   0. Back to Main Menu
echo.
echo NOTE: Transport Options:
echo   - Option 1 ^(stdio^): Default MCP mode for Claude Code
echo   - Option 2 ^(Single HTTP^): HTTP server on port 8765 for MCP access
echo.
set "transport_choice="
set /p transport_choice="Select transport (0-2): "

REM Handle empty input or back option
if not defined transport_choice goto menu_restart
if "!transport_choice!"=="" goto menu_restart
if "!transport_choice!"=="0" goto menu_restart

if "!transport_choice!"=="1" goto start_server_stdio
if "!transport_choice!"=="2" goto start_server_http

echo [ERROR] Invalid choice. Please select 0-2.
pause
goto start_server

:start_server_stdio
echo.
echo [INFO] Starting MCP Server (stdio transport)...
echo [INFO] This server integrates with Claude Code for semantic search
echo [INFO] The server will run in stdio mode - this is normal
echo [INFO] Press Ctrl+C to stop the server
echo ==================================================
echo.

REM Check if Python exists
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Python executable not found: .venv\Scripts\python.exe
    pause
    goto menu_restart
)

REM Start the MCP server with stdio
".\.venv\Scripts\python.exe" -m mcp_server.server --transport stdio
set "SERVER_EXIT_CODE=!ERRORLEVEL!"

echo.
if "!SERVER_EXIT_CODE!"=="0" (
    echo [INFO] MCP server stopped normally
) else (
    echo [ERROR] MCP server failed with exit code: !SERVER_EXIT_CODE!
    echo [INFO] Check error messages above for troubleshooting
)
pause
goto menu_restart


:start_server_http
echo.
echo [INFO] Starting HTTP server on port 8765...
echo [INFO] Server URL: http://localhost:8765/mcp
echo [INFO] Press Ctrl+C to stop the server
echo ==================================================
echo.

REM Validate batch file exists
if not exist "scripts\batch\start_mcp_http.bat" (
    echo [ERROR] Batch file not found: scripts\batch\start_mcp_http.bat
    pause
    goto menu_restart
)

start "MCP HTTP Server (8765)" cmd /k "scripts\batch\start_mcp_http.bat"
goto menu_restart

:debug_mode
echo.
echo [INFO] Starting Debug HTTP Server on port 8765...
echo [INFO] Server URL: http://localhost:8765/mcp
echo [INFO] Debug flags: MCP_DEBUG=1, CLAUDE_SEARCH_DEBUG=1
echo ==================================================
echo.

REM Validate batch file exists
if not exist "scripts\batch\start_mcp_debug.bat" (
    echo [ERROR] Batch file not found: scripts\batch\start_mcp_debug.bat
    pause
    goto menu_restart
)

start "MCP Debug Server (8765)" cmd /k "scripts\batch\start_mcp_debug.bat"
goto menu_restart

:run_unit_tests
echo.
echo === Run Unit Tests ===
echo.
echo [INFO] Running unit tests for core components...
echo [INFO] This will test chunking, indexing, search, and utility modules.
echo.
".\.venv\Scripts\python.exe" -m pytest tests/unit/ -v --tb=short
if "!ERRORLEVEL!" neq "0" (
    echo.
    echo [WARNING] Some tests failed. Check output above for details.
    echo [INFO] This is normal during active development
) else (
    echo.
    echo [OK] All unit tests passed!
)
echo.
echo.
goto menu_restart

:run_fast_integration_tests
echo.
echo === Run Fast Integration Tests ===
echo.
echo [INFO] Running fast integration tests (^< 5s each)...
echo [INFO] This will test quick workflows, system integration, and MCP server functionality.
echo [INFO] Expected duration: ~2 minutes
echo.
".\.venv\Scripts\python.exe" -m pytest tests/fast_integration/ -v --tb=short
if "!ERRORLEVEL!" neq "0" (
    echo.
    echo [WARNING] Some tests failed. Check output above for details.
    echo [INFO] This is normal during active development
) else (
    echo.
    echo [OK] All fast integration tests passed!
)
echo.
goto menu_restart

:run_slow_integration_tests
echo.
echo === Run Slow Integration Tests ===
echo.
echo [INFO] Running slow integration tests (^> 10s each)...
echo [INFO] This will test complete workflows, advanced features, and relationship extraction.
echo [INFO] Expected duration: ~10 minutes
echo [WARNING] These tests use real embeddings and take significant time.
echo.
".\.venv\Scripts\python.exe" -m pytest tests/slow_integration/ -v --tb=short
if "!ERRORLEVEL!" neq "0" (
    echo.
    echo [WARNING] Some tests failed. Check output above for details.
    echo [INFO] This is normal during active development
) else (
    echo.
    echo [OK] All slow integration tests passed!
)
echo.
goto menu_restart

:run_regression_tests
echo.
echo === Run Regression Tests ===
echo.
echo [INFO] Running regression tests for configuration validation and scripts...
echo [INFO] This will validate MCP configuration structure and system setup.
echo.
echo Running MCP Configuration Test...
echo.
powershell -ExecutionPolicy Bypass -File "tests\regression\test_mcp_configuration.ps1"
if "!ERRORLEVEL!" neq "0" (
    echo.
    echo [WARNING] Configuration validation failed. Check output above for details.
    echo [INFO] Run: .\scripts\batch\manual_configure.bat to fix
) else (
    echo.
    echo [OK] All regression tests passed!
)
echo.
goto menu_restart

:installation_menu
echo.
echo === Installation ^& Setup ===
echo.
echo   1. Run Full Installation ^(install-windows.cmd^)
echo   2. Verify Installation Status
echo   3. Configure Claude Code Integration
echo   4. Check CUDA/CPU Mode
echo   0. Back to Main Menu
echo.
set "inst_choice="
set /p inst_choice="Select option (0-4): "

REM Handle empty input gracefully
if not defined inst_choice (
    cls
    goto installation_menu
)
if "!inst_choice!"=="" (
    cls
    goto installation_menu
)

if "!inst_choice!"=="1" goto run_installer
if "!inst_choice!"=="2" goto verify_install
if "!inst_choice!"=="3" goto configure_claude
if "!inst_choice!"=="4" goto check_system
if "!inst_choice!"=="0" goto menu_restart

echo [ERROR] Invalid choice. Please select 0-4.
pause
cls
goto installation_menu

:search_config_menu
echo.
echo === Search Configuration ===
echo.
echo   1. View Current Configuration       - Show all active settings
echo   2. Search Mode Configuration        - Mode, weights, parallel search
echo   3. Select Embedding Model           - Choose model by VRAM ^(BGE-M3/F2LLM/Gemma/Qwen3^)
echo   4. Configure Neural Reranker        - Cross-encoder reranking ^(+15-25%% quality^)
echo   5. Entity Tracking Configuration    - Symbol tracking, import/class context
echo   6. Configure Chunking Settings      - Chunk merging, AST splitting ^(+4.3 Recall@5^)
echo   7. Performance Settings             - GPU acceleration, VRAM management, auto-reindex
echo   8. Output ^& Ranking Enhancements    - Source ordering, centrality boost, doc demotion
echo   9. Reset to Defaults                - Restore optimal default settings
echo   R. Retrieval Expansion              - Multi-hop, ego-graph, parent retrieval
echo   I. Indexing ^& Call Graph            - LSP resolver, chunk cache, project overrides
echo   O. Observability                    - OTel tracing ^(restart required^)
echo   T. Tuned Parameters ^(read-only^)     - Benchmark-locked values, probe status
echo   0. Back to Main Menu
echo.
set "search_choice="
set /p search_choice="Select option (0-9, R, I, O, T): "

REM Handle empty input gracefully
if not defined search_choice (
    cls
    goto search_config_menu
)
if "!search_choice!"=="" (
    cls
    goto search_config_menu
)

if "!search_choice!"=="1" goto view_config
if "!search_choice!"=="2" goto search_mode_menu
if "!search_choice!"=="3" goto select_embedding_model
if "!search_choice!"=="4" goto configure_reranker
if "!search_choice!"=="5" goto entity_tracking_menu
if "!search_choice!"=="6" goto configure_chunking
if "!search_choice!"=="7" goto performance_settings_menu
if "!search_choice!"=="8" goto output_ranking_menu
if "!search_choice!"=="9" goto reset_config
if /i "!search_choice!"=="R" goto retrieval_expansion_menu
if /i "!search_choice!"=="I" goto indexing_callgraph_menu
if /i "!search_choice!"=="O" goto observability_menu
if /i "!search_choice!"=="T" goto tuned_parameters
if "!search_choice!"=="0" goto menu_restart

echo [ERROR] Invalid choice. Please select 0-9, R, I, O, or T.
pause
cls
goto search_config_menu

:search_mode_menu
echo.
echo === Search Mode Configuration ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Search Mode:', cfg.search_mode.default_mode); print('  BM25 Weight:', cfg.search_mode.bm25_weight); print('  Dense Weight:', cfg.search_mode.dense_weight); print('  Default K:', cfg.search_mode.default_k); print('  Parallel Search:', 'Enabled' if cfg.performance.use_parallel_search else 'Disabled'); print('  Semantic Intent:', 'Enabled' if cfg.intent.semantic_enabled else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Set Search Mode              - Hybrid/Semantic/BM25/Auto ^(Auto recommended - intent-driven^)
echo   2. Configure Search Weights     - Balance BM25 vs semantic matching
echo   3. Configure Parallel Search    - Run BM25+Dense in parallel ^(faster^)
echo   4. Toggle Semantic Intent       - Use anchor embeddings for intent classification
echo   5. Set Default K                - Results returned per search ^(before rerank/expansion^)
echo   0. Back to Search Configuration
echo.
set "mode_choice="
set /p mode_choice="Select option (0-5): "

REM Handle empty input gracefully
if not defined mode_choice (
    cls
    goto search_mode_menu
)
if "!mode_choice!"=="" (
    cls
    goto search_mode_menu
)

if "!mode_choice!"=="1" goto set_search_mode
if "!mode_choice!"=="2" goto set_weights
if "!mode_choice!"=="3" goto configure_parallel_search
if "!mode_choice!"=="4" goto toggle_semantic_intent
if "!mode_choice!"=="5" goto set_default_k
if "!mode_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-5.
pause
cls
goto search_mode_menu

:entity_tracking_menu
echo.
echo === Entity Tracking Configuration ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Entity Tracking:', 'Enabled' if cfg.performance.enable_entity_tracking else 'Disabled'); print('  Import Context:', 'Enabled' if cfg.embedding.enable_import_context else 'Disabled'); print('  Class Context:', 'Enabled' if cfg.embedding.enable_class_context else 'Disabled'); print('  File Summaries:', 'Enabled' if cfg.chunking.enable_file_summaries else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Configure Entity Tracking    - Enable/disable symbol tracking
echo   2. Configure Context Enhancement - Import/class context in embeddings ^(+1-5%% quality^)
echo   3. Configure Summary Chunks      - File-level summaries ^(A2^)
echo   0. Back to Search Configuration
echo.
set "entity_choice="
set /p entity_choice="Select option (0-3): "

REM Handle empty input gracefully
if not defined entity_choice (
    cls
    goto entity_tracking_menu
)
if "!entity_choice!"=="" (
    cls
    goto entity_tracking_menu
)

if "!entity_choice!"=="1" goto configure_entity_tracking
if "!entity_choice!"=="2" goto configure_context_enhancement
if "!entity_choice!"=="3" goto configure_summary_chunks
if "!entity_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-3.
pause
cls
goto entity_tracking_menu

:configure_summary_chunks
echo.
echo === Configure Summary Chunks ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  File Summaries:', 'Enabled' if cfg.chunking.enable_file_summaries else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable File Summaries        - Module-level summaries ^(A2^)
echo   2. Disable File Summaries       - Skip file summary generation
echo   0. Back to Entity Tracking Configuration
echo.
set "summary_choice="
set /p summary_choice="Select option (0-2): "

if not defined summary_choice goto entity_tracking_menu
if "!summary_choice!"=="" goto entity_tracking_menu
if "!summary_choice!"=="0" goto entity_tracking_menu

if "!summary_choice!"=="1" (
    echo.
    echo [INFO] Enabling file summaries...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.enable_file_summaries = True; mgr.save_config(cfg); print('[OK] File summaries enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Module-level summary chunks will be generated
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto summary_chunks_end
)
if "!summary_choice!"=="2" (
    echo.
    echo [INFO] Disabling file summaries...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.enable_file_summaries = False; mgr.save_config(cfg); print('[OK] File summaries disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] File summary generation will be skipped
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto summary_chunks_end
)
echo [ERROR] Invalid choice. Please select 0-2.
:summary_chunks_end
pause
goto configure_summary_chunks

:retrieval_expansion_menu
echo.
echo === Retrieval Expansion ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Multi-Hop Search:', 'Enabled' if cfg.multi_hop.enabled else 'Disabled'); print('  Multi-Hop Count:', cfg.multi_hop.hop_count); print('  Ego-Graph Expansion:', 'Enabled' if cfg.ego_graph.enabled else 'Disabled'); print('  Ego-Graph K-Hops:', cfg.ego_graph.k_hops); print('  Ego-Graph Expansion Mode:', cfg.ego_graph.expansion_mode); print('  Parent Retrieval:', 'Enabled' if cfg.parent_retrieval.enabled else 'Disabled'); print('  Include Parent Content:', cfg.parent_retrieval.include_parent_content)" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo All settings below are query-time only - applied via config reload, no re-index needed.
echo.
echo   1. Enable Multi-Hop Search
echo   2. Disable Multi-Hop Search
echo   3. Set Multi-Hop Count           - Number of expansion hops ^(1-3^)
echo   4. Enable Ego-Graph Expansion    - RepoGraph-style neighbor expansion
echo   5. Disable Ego-Graph Expansion
echo   6. Set Ego-Graph K-Hops          - Number of hops ^(1-3^)
echo   7. Set Ego-Graph Expansion Mode  - bfs ^(default^) or ppr ^(Personalized PageRank^)
echo   8. Enable Parent Retrieval       - EXPERIMENTAL: parents get score=0, no ranking value
echo   9. Disable Parent Retrieval      - Default; recommended
echo   A. Enable Include Parent Content
echo   B. Disable Include Parent Content
echo   0. Back to Search Configuration
echo.
set "retrieval_choice="
set /p retrieval_choice="Select option (0-9, A, B): "

REM Handle empty input gracefully
if not defined retrieval_choice (
    cls
    goto retrieval_expansion_menu
)
if "!retrieval_choice!"=="" (
    cls
    goto retrieval_expansion_menu
)

if "!retrieval_choice!"=="1" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.multi_hop.enabled = True; mgr.save_config(cfg); print('[OK] Multi-hop search enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="2" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.multi_hop.enabled = False; mgr.save_config(cfg); print('[OK] Multi-hop search disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="3" (
    echo.
    set "hop_count_val="
    set /p hop_count_val="Enter multi-hop count (1-3): "
    if defined hop_count_val (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, MultiHopConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = int('!hop_count_val!'); err = validate_field_value(MultiHopConfig, 'hop_count', val); assert err is None, err; cfg.multi_hop.hop_count = val; mgr.save_config(cfg); print('[OK] Multi-hop count updated to !hop_count_val!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number between 1 and 3.
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="4" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.ego_graph.enabled = True; mgr.save_config(cfg); print('[OK] Ego-graph expansion enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="5" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.ego_graph.enabled = False; mgr.save_config(cfg); print('[OK] Ego-graph expansion disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="6" (
    echo.
    set "k_hops_val="
    set /p k_hops_val="Enter ego-graph k-hops (1-3): "
    if defined k_hops_val (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, EgoGraphConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = int('!k_hops_val!'); err = validate_field_value(EgoGraphConfig, 'k_hops', val); assert err is None, err; cfg.ego_graph.k_hops = val; mgr.save_config(cfg); print('[OK] Ego-graph k-hops updated to !k_hops_val!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number between 1 and 3.
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="7" (
    echo.
    set "expansion_mode_val="
    set /p expansion_mode_val="Enter expansion mode (bfs or ppr): "
    if defined expansion_mode_val (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, EgoGraphConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = '!expansion_mode_val!'.strip().lower(); err = validate_field_value(EgoGraphConfig, 'expansion_mode', val); assert err is None, err; cfg.ego_graph.expansion_mode = val; mgr.save_config(cfg); print('[OK] Ego-graph expansion mode updated to', val)" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Must be 'bfs' or 'ppr'.
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="8" (
    echo.
    echo [WARN] Experimental: parent chunks get score=0 and have no ranking value ^(config.py:371^).
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.parent_retrieval.enabled = True; mgr.save_config(cfg); print('[OK] Parent retrieval enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="9" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.parent_retrieval.enabled = False; mgr.save_config(cfg); print('[OK] Parent retrieval disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if /i "!retrieval_choice!"=="A" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.parent_retrieval.include_parent_content = True; mgr.save_config(cfg); print('[OK] Include parent content enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if /i "!retrieval_choice!"=="B" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.parent_retrieval.include_parent_content = False; mgr.save_config(cfg); print('[OK] Include parent content disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto retrieval_menu_end
)
if "!retrieval_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-9, A, or B.
:retrieval_menu_end
pause
cls
goto retrieval_expansion_menu

:indexing_callgraph_menu
echo.
echo === Indexing ^& Call Graph ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  LSP Call-Graph Resolver:', 'Enabled' if cfg.call_graph.lsp_enabled else 'Disabled'); print('  Chunk Embedding Cache:', 'Enabled' if cfg.embedding.enable_chunk_cache else 'Disabled'); print('  Project Overrides:', 'Enabled' if cfg.performance.enable_project_overrides else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo Note: CLAUDE_DISABLE_PROJECT_OVERRIDES env var is checked first and wins
echo regardless of the Project Overrides setting below ^(ADR-0014^).
echo.
echo All settings below are index-time - re-index the project to apply changes.
echo.
echo   1. Enable LSP Call-Graph Resolver   - Default; highest accuracy (0.98), slower indexing
echo   2. Disable LSP Call-Graph Resolver  - AST + pyan3 + LibCST only (no LSP edges)
echo   3. Enable Chunk Embedding Cache     - 43x reindex speedup
echo   4. Disable Chunk Embedding Cache
echo   5. Enable Project Overrides         - Per-project auto-tuning ^(ADR-0014^)
echo   6. Disable Project Overrides
echo   0. Back to Search Configuration
echo.
set "idxcg_choice="
set /p idxcg_choice="Select option (0-6): "

REM Handle empty input gracefully
if not defined idxcg_choice (
    cls
    goto indexing_callgraph_menu
)
if "!idxcg_choice!"=="" (
    cls
    goto indexing_callgraph_menu
)

if "!idxcg_choice!"=="1" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.call_graph.lsp_enabled = True; mgr.save_config(cfg); print('[OK] LSP call-graph resolver enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="2" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.call_graph.lsp_enabled = False; mgr.save_config(cfg); print('[OK] LSP call-graph resolver disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="3" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_chunk_cache = True; mgr.save_config(cfg); print('[OK] Chunk embedding cache enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="4" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_chunk_cache = False; mgr.save_config(cfg); print('[OK] Chunk embedding cache disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="5" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_project_overrides = True; mgr.save_config(cfg); print('[OK] Project overrides enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="6" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_project_overrides = False; mgr.save_config(cfg); print('[OK] Project overrides disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
    )
    goto idxcg_menu_end
)
if "!idxcg_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-6.
:idxcg_menu_end
pause
cls
goto indexing_callgraph_menu

:observability_menu
echo.
echo === Observability ^(OTel Tracing^) ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Observability:', 'Enabled' if cfg.observability.enabled else 'Disabled'); print('  Exporter:', cfg.observability.exporter); print('  OTLP Endpoint:', cfg.observability.otlp_endpoint); print('  Capture Query Text:', cfg.observability.capture_query_text)" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo All settings below require a SERVER RESTART to apply - config reload is not enough
echo ^(init_observability runs once at server startup^).
echo.
echo   1. Enable Observability
echo   2. Disable Observability
echo   3. Set OTLP Endpoint
echo   4. Set Exporter                 - otlp / console / none
echo   5. Enable Capture Query Text    - WARNING: sends raw query text to the collector
echo   6. Disable Capture Query Text   - Default; fail-closed
echo   0. Back to Search Configuration
echo.
set "obs_choice="
set /p obs_choice="Select option (0-6): "

REM Handle empty input gracefully
if not defined obs_choice (
    cls
    goto observability_menu
)
if "!obs_choice!"=="" (
    cls
    goto observability_menu
)

if "!obs_choice!"=="1" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.observability.enabled = True; mgr.save_config(cfg); print('[OK] Observability enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Restart the server to apply changes
    )
    goto obs_menu_end
)
if "!obs_choice!"=="2" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.observability.enabled = False; mgr.save_config(cfg); print('[OK] Observability disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Restart the server to apply changes
    )
    goto obs_menu_end
)
if "!obs_choice!"=="3" (
    echo.
    set "otlp_endpoint_val="
    set /p otlp_endpoint_val="Enter OTLP endpoint URL: "
    if defined otlp_endpoint_val (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.observability.otlp_endpoint = '!otlp_endpoint_val!'; mgr.save_config(cfg); print('[OK] OTLP endpoint updated to !otlp_endpoint_val!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            echo [INFO] Restart the server to apply changes
        )
    )
    goto obs_menu_end
)
if "!obs_choice!"=="4" (
    echo.
    set "exporter_val="
    set /p exporter_val="Enter exporter (otlp, console, or none): "
    if defined exporter_val (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, ObservabilityConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = '!exporter_val!'.strip().lower(); err = validate_field_value(ObservabilityConfig, 'exporter', val); assert err is None, err; cfg.observability.exporter = val; mgr.save_config(cfg); print('[OK] Exporter updated to', val)" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Must be 'otlp', 'console', or 'none'.
        ) else (
            echo [INFO] Restart the server to apply changes
        )
    )
    goto obs_menu_end
)
if "!obs_choice!"=="5" (
    echo.
    echo [WARN] Query text can contain sensitive information ^(paths, identifiers, secrets in comments^).
    echo [WARN] This will be sent to the configured OTel collector.
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.observability.capture_query_text = True; mgr.save_config(cfg); print('[OK] Capture query text enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Restart the server to apply changes
    )
    goto obs_menu_end
)
if "!obs_choice!"=="6" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.observability.capture_query_text = False; mgr.save_config(cfg); print('[OK] Capture query text disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Restart the server to apply changes
    )
    goto obs_menu_end
)
if "!obs_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-6.
:obs_menu_end
pause
cls
goto observability_menu

:tuned_parameters
echo.
echo === Tuned Parameters ^(read-only^) ===
echo.
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config, get_config_manager; from search.index_probe import BENCHMARK_LOCK_CITATIONS as _cit; cfg = get_search_config(); meta = get_config_manager().get_active_overrides_meta(); print('--- Benchmark-Locked (do not re-tune - see ADRs / recorded sweeps) ---'); [print(f'  {_k}:', getattr(getattr(cfg, _k.split('.')[0]), _k.split('.')[1]), '-', _cit[_k]) for _k in sorted(_cit)]; print(); print('--- Probe-Managed: Override (this value is OVERWRITTEN after re-index if a rule fires) ---'); print('  embedding.batch_size:', cfg.embedding.batch_size); print('  performance.dynamic_batch_max:', cfg.performance.dynamic_batch_max); print('  performance.max_chunking_workers:', cfg.performance.max_chunking_workers); print('  reranker.enabled:', cfg.reranker.enabled); print('  reranker.batch_size:', cfg.reranker.batch_size); print('  performance.vram_limit_fraction:', cfg.performance.vram_limit_fraction); print('  performance.prefer_bf16:', cfg.performance.prefer_bf16); print('  chunking.glsl_filter_td_prefix:', cfg.chunking.glsl_filter_td_prefix); print(); print('--- Probe-Managed: Observation only (report-only, NEVER applied to config) ---'); print('  embedding.model_name:', cfg.embedding.model_name); print('  chunking.max_split_chars:', cfg.chunking.max_split_chars); print('  chunking.max_chunk_lines:', cfg.chunking.max_chunk_lines); print('  ego_graph.max_neighbors_per_hop:', cfg.ego_graph.max_neighbors_per_hop); print(); print('--- Per-Project Overrides ---'); print('  Active:', meta is not None); print('  Path:', meta['path'] if meta else 'N/A'); print('  Probe Version:', meta['probe_version'] if meta else 'N/A'); print('  Generated At:', meta['generated_at'] if meta else 'N/A'); print('  Keys:', ', '.join(meta['keys']) if meta else 'N/A')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   0. Back to Search Configuration
echo.
pause
goto search_config_menu

:project_management_menu
echo.
echo === Project Management ===
echo.
echo   1. Index New Project
echo   2. Re-index Existing Project ^(Incremental^)
echo   3. Force Re-index Existing Project ^(Full^)
echo   4. List Indexed Projects
echo   5. Switch to Project
echo   6. Clear Project Indexes
echo   7. View Storage Statistics
echo   8. Make SCIP Index ^(Rust, rust-analyzer^)
echo   9. Make SCIP Index + Full Index Pass ^(Rust^)
echo   0. Back to Main Menu
echo.
echo   Options 2, 3, 8 and 9 accept several project numbers ^(1,3,5 or 1 3 5^).
echo.
set "pm_choice="
set /p pm_choice="Select option (0-9): "

REM Handle empty input gracefully
if not defined pm_choice (
    cls
    goto project_management_menu
)
if "!pm_choice!"=="" (
    cls
    goto project_management_menu
)

if "!pm_choice!"=="1" goto index_new_project
if "!pm_choice!"=="2" goto reindex_existing_project
if "!pm_choice!"=="3" goto force_reindex_project
if "!pm_choice!"=="4" goto list_projects_menu
if "!pm_choice!"=="5" goto switch_to_project
if "!pm_choice!"=="6" goto clear_project_indexes
if "!pm_choice!"=="7" goto storage_stats
if "!pm_choice!"=="8" goto make_scip_index
if "!pm_choice!"=="9" goto make_scip_index_full
if "!pm_choice!"=="0" goto menu_restart

echo [ERROR] Invalid choice. Please select 0-9.
pause
cls
goto project_management_menu

:advanced_menu
echo.
echo === Developer Options ===
echo.
echo   1. Start Server in Debug Mode
echo   2. Run Unit Tests
echo   3. Run Fast Integration Tests (100 tests, ~2 min)
echo   4. Run Slow Integration Tests (108 tests, ~10 min)
echo   5. Run Regression Tests
echo   0. Back to Main Menu
echo.
set "adv_choice="
set /p adv_choice="Select option (0-5): "

REM Handle empty input gracefully
if not defined adv_choice (
    cls
    goto advanced_menu
)
if "!adv_choice!"=="" (
    cls
    goto advanced_menu
)

if "!adv_choice!"=="1" goto debug_mode
if "!adv_choice!"=="2" goto run_unit_tests
if "!adv_choice!"=="3" goto run_fast_integration_tests
if "!adv_choice!"=="4" goto run_slow_integration_tests
if "!adv_choice!"=="5" goto run_regression_tests
if "!adv_choice!"=="0" goto menu_restart

echo [ERROR] Invalid choice. Please select 0-5.
pause
cls
goto advanced_menu

REM Project Management Functions
:index_new_project
echo.
echo === Index New Project ===
echo.
echo Enter the full path to the project directory to index.
echo.
echo Examples:
echo   C:\Projects\MyProject
echo   D:\Code\WebApp
echo   F:\Development\TouchDesigner\MyToeFile
echo.
set "new_project_path="
set /p new_project_path="Project path (or press Enter to cancel): "

REM Handle cancel
if not defined new_project_path goto project_management_menu
if "!new_project_path!"=="" goto project_management_menu

REM Remove quotes if present
set "new_project_path=%new_project_path:"=%"
if "%new_project_path:~-1%"=="\" set "new_project_path=%new_project_path:~0,-1%"

REM Validate path exists
if not exist "%new_project_path%" (
    echo.
    echo [ERROR] Path does not exist: %new_project_path%
    echo [INFO] Please check the path and try again
    echo.
    echo Press any key to retry...
    pause >nul
    goto index_new_project
)

REM Validate it's a directory
if not exist "%new_project_path%\*" (
    echo.
    echo [ERROR] Path is not a directory: %new_project_path%
    pause
    goto index_new_project
)

:index_new_project_filters
REM Prompt for directory filters (optional)
echo.
echo === Directory Filters (Optional) ===
echo.
echo Specify directories to include or exclude from indexing.
echo Paths may be relative to the project root OR absolute.
echo.
echo   a/b            -^> root-anchored (matches only project_root/a/b)
echo   foo*           -^> matches "foo*" at ANY depth, plus its subfolders
echo   D:\full\path   -^> absolute paths are resolved against the project root
echo.
echo Include behaves differently depending on what you name:
echo   - A path reaching into venv, site-packages, node_modules, etc. is
echo     ADDITIVE - added on top of your normal project scope, other
echo     source folders still get indexed as usual.
echo   - Any other path is NARROWING - indexing is restricted to ONLY the
echo     path(s) you name (e.g. "src/core" alone means ONLY src/core).
echo Mixing both types unions them. Exclude is always ADDITIVE - it adds
echo to the built-in exclusions, it never replaces them.
echo.
echo Examples:
echo   Include: src/core,lib/utils                     -^> ONLY these (narrowing)
echo   Include: venv/Lib/site-packages/torch            -^> your source + torch (additive)
echo   Include: src/core,venv/Lib/site-packages/torch   -^> src/core + torch (mixed)
echo   Exclude: tests,vendor,docs
echo.
echo Pressing Enter for BOTH fields clears any filters stored from a
echo previous index of this project (this menu always indexes "new").
echo.
set "include_filter="
set "exclude_filter="
set /p include_filter="Include directories (comma- or space-separated; non-dependency paths NARROW to just them, Enter=index everything): "
set /p exclude_filter="Exclude directories (comma- or space-separated, added to built-in exclusions, Enter=none): "

REM Strip spaces after commas for proper argument parsing
if defined include_filter set "include_filter=!include_filter:, =,!"
if defined exclude_filter set "exclude_filter=!exclude_filter:, =,!"

REM A trailing backslash would escape the closing quote of the quoted argv value
if defined include_filter if "!include_filter:~-1!"=="\" set "include_filter=!include_filter:~0,-1!"
if defined exclude_filter if "!exclude_filter:~-1!"=="\" set "exclude_filter=!exclude_filter:~0,-1!"

REM Build filter arguments
set "filter_args="
if defined include_filter if not "!include_filter!"=="" (
    set "filter_args=--include-dirs "!include_filter!""
)
if defined exclude_filter if not "!exclude_filter!"=="" (
    if defined filter_args (
        set "filter_args=!filter_args! --exclude-dirs "!exclude_filter!""
    ) else (
        set "filter_args=--exclude-dirs "!exclude_filter!""
    )
)

echo.
set "preview_choice="
set /p preview_choice="Preview this filter set before indexing? Recommended when including dependency-tree paths (y/N): "
if /i "!preview_choice!"=="y" (
    echo.
    echo === Filter Preview [dry run - no files indexed, no changes made] ===
    echo.
    ".\.venv\Scripts\python.exe" tools\batch_index.py --path "!new_project_path!" --mode new !filter_args! --dry-run
    set "dry_run_rc=!ERRORLEVEL!"
    echo.
    if not "!dry_run_rc!"=="0" (
        echo [WARN] The preview above reported a problem with this filter set -
        echo [WARN] review the ADDITIVE/NARROWING breakdown and any [ERROR]/[WARN] lines.
        echo.
    )
    set "proceed_choice="
    set /p proceed_choice="Proceed with indexing using these filters? ^(Y/n, or E to edit filters^): "
    if /i "!proceed_choice!"=="n" goto project_management_menu
    if /i "!proceed_choice!"=="e" goto index_new_project_filters
)

echo.
echo [INFO] Indexing new project: !new_project_path!
echo [INFO] This will create a new index and Merkle snapshot
echo [INFO] Mode: New (first-time full index)
if defined include_filter if not "!include_filter!"=="" (
    echo [INFO] Include dirs: !include_filter!
)
if defined exclude_filter if not "!exclude_filter!"=="" (
    echo [INFO] Exclude dirs: !exclude_filter!
)
echo.

REM Release resources from running MCP server (if any) BEFORE indexing
netstat -an 2>nul | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] MCP Server detected on port 8765 - releasing resources first...
    powershell -Command "try { $r = Invoke-WebRequest -Uri 'http://localhost:8765/cleanup' -Method POST -TimeoutSec 10 -UseBasicParsing; Write-Host '[OK] Server resources released' } catch { Write-Host '[WARNING] Could not release server resources:' $_.Exception.Message }"
    echo.
)

echo [INFO] Loading Python modules...

".\.venv\Scripts\python.exe" tools\batch_index.py --path "!new_project_path!" --mode new !filter_args!
if errorlevel 1 (
    echo.
    echo [ERROR] Indexing failed with exit code: !ERRORLEVEL!
) else (
    echo.
    echo [OK] Indexing completed successfully.
)
echo.
goto menu_restart

:reindex_existing_project
echo.
echo === Re-index Existing Project (Incremental) ===
echo.
echo This uses Merkle tree change detection and batch removal optimization.
echo Only changed files will be processed (fast).
echo.

REM Get project selection (one or more)
call :select_indexed_project "re-index incrementally" "index multi"
if errorlevel 1 goto project_management_menu

echo.
echo [INFO] Mode: Incremental (detects changes only, uses batch removal)
echo [INFO] Projects: !SELECTED_COUNT!
call :run_project_chain incremental
goto menu_restart

:force_reindex_project
echo.
echo === Force Reindex Project (Full) ===
echo.
echo This will bypass Merkle snapshot and re-index everything.
echo Use this if you see "No changes detected" but files should be indexed.
echo.

REM Get project selection (one or more)
call :select_indexed_project "force reindex (full)" "index multi"
if errorlevel 1 goto project_management_menu

echo.
echo [INFO] Mode: Full (bypasses snapshot, indexes everything)
echo [INFO] Projects: !SELECTED_COUNT!
call :run_project_chain force
goto menu_restart

:make_scip_index
echo.
echo === Make SCIP Index (Rust) ===
echo.
echo Runs rust-analyzer scip on an indexed Cargo workspace and stores the result
echo with a hash of every .rs file in the project's storage folder.
echo Large workspaces take about 10 minutes and up to 16 GB of RAM ^(hyprzero^).
echo Close memory-heavy apps first. Set call_graph.rust_scip to true, then reindex, to use it.
echo Projects without a Cargo.toml are skipped.
echo.

REM Get project selection (one or more)
call :select_indexed_project "make a SCIP index for" "scip multi"
if errorlevel 1 goto project_management_menu

set "scip_confirm="
set /p scip_confirm="Start rust-analyzer for !SELECTED_COUNT! project(s) now? (y/N): "
if /i not "!scip_confirm!"=="y" goto project_management_menu

call :run_project_chain scip
goto menu_restart

:make_scip_index_full
echo.
echo === Make SCIP Index + Full Index Pass (Rust) ===
echo.
echo For each project: rust-analyzer scip, then a full index pass, so the call
echo graph reads the new SCIP table at once. An incremental pass would not: with
echo no changed files it does not rebuild the call graph.
echo Each SCIP run on a large workspace takes about 10 minutes and up to 16 GB of
echo RAM ^(hyprzero^). Close memory-heavy apps first.
echo Projects without a Cargo.toml are skipped. Projects with call_graph.rust_scip
echo off get the SCIP index only.
echo.

REM Get project selection (one or more), with each project's rust_scip setting
call :select_indexed_project "make a SCIP index and a full index pass for" "rustscip multi"
if errorlevel 1 goto project_management_menu

set "SCIP_OFF_COUNT=0"
for /f "usebackq tokens=1-4 delims=|" %%a in ("%SELECTED_LIST%") do (
    if /i not "%%d"=="on" (
        if "!SCIP_OFF_COUNT!"=="0" echo [WARN] call_graph.rust_scip is off for these projects - SCIP index only, no full index pass:
        set /a SCIP_OFF_COUNT+=1
        echo          %%a
    )
)

set "scip_confirm="
set /p scip_confirm="Start for !SELECTED_COUNT! project(s) now? (y/N): "
if /i not "!scip_confirm!"=="y" goto project_management_menu

call :run_project_chain scip_full
goto menu_restart

:list_projects_menu
echo.
echo === Indexed Projects ===
echo.
".\.venv\Scripts\python.exe" scripts\list_projects_display.py --scip --freshness 2>nul
if errorlevel 1 (
    echo [ERROR] Could not retrieve project list
    echo [INFO] Storage directory may not exist yet
)
echo.
pause
goto project_management_menu

:clear_project_indexes
echo.
echo === Clear Project Indexes ===
echo.

set "TEMP_PROJECTS=%TEMP%\mcp_projects.txt"
".\.venv\Scripts\python.exe" -c "from mcp_server.storage_manager import get_storage_dir; from pathlib import Path; import json; storage = get_storage_dir(); projects = list((storage / 'projects').glob('*/project_info.json')); [print(f'{i+1}|{(d:=json.load(open(p)))[\"project_name\"]}|{d[\"project_path\"]}|{p.parent.name}|{d.get(\"embedding_model\",\"unknown\").split(\"/\")[-1]}|{d.get(\"model_dimension\",0)}') for i, p in enumerate(projects)]" > "%TEMP_PROJECTS%" 2>nul

REM Check if any projects exist
findstr /R "." "%TEMP_PROJECTS%" >nul 2>&1
if errorlevel 1 (
    echo [INFO] No indexed projects found.
    del "%TEMP_PROJECTS%" 2>nul
    echo.
    pause
    goto project_management_menu
)

echo Select project to clear index:
echo.
for /f "usebackq tokens=1,2,3,4,5,6 delims=|" %%a in ("%TEMP_PROJECTS%") do (
    echo   %%a. %%b [%%e %%fd]
    echo      Path: %%c
    echo.
)
echo   X. Remove All Indices
echo   0. Cancel

echo.
set "project_choice="
set /p project_choice="Select project number(s) (comma/space separated, 0 to cancel, X for all): "

REM DIAGNOSTIC: log raw input to trace unexpected behavior (see %TEMP%\mcp_clear_diag.log)
>> "%TEMP%\mcp_clear_diag.log" echo [%DATE% %TIME%] choice="!project_choice!" temp="%TEMP%" cwd="%CD%"

REM Handle empty input
if not defined project_choice goto :cancel_and_return
if "!project_choice!"=="" goto :cancel_and_return

REM Reject wildcard characters that cmd expands in for-loop token sets
echo.!project_choice! | findstr /R "[*?]" >nul 2>&1 && (
    echo.
    echo [ERROR] Invalid input. Use digits, comma/space separated, X, or 0.
    echo.
    pause
    goto clear_project_indexes
)
REM Defensive early-out: exact "0" cancels without entering the tokenizer
if "!project_choice!"=="0" goto :cancel_and_return

REM Tokenize, dedupe, and detect sentinel tokens (cmd for splits on commas and spaces)
set "HAS_X=0"
set "HAS_ZERO=0"
set "tokens="
set "dedup_choice="
set "token_count=0"
for %%i in (!project_choice!) do (
    if "%%i"=="0" set "HAS_ZERO=1"
    if /i "%%i"=="X" set "HAS_X=1"
    REM Brackets prevent substring match (e.g. "1" matching "10" in "[10]")
    echo.!tokens! | findstr /L /C:"[%%i]" >nul 2>&1 || (
        set "tokens=!tokens![%%i] "
        set "dedup_choice=!dedup_choice!%%i "
        set /a token_count+=1
    )
)

REM DIAGNOSTIC: log tokenizer state
>> "%TEMP%\mcp_clear_diag.log" echo [%DATE% %TIME%] HAS_ZERO=!HAS_ZERO! HAS_X=!HAS_X! count=!token_count! dedup="!dedup_choice!"

REM Enforce sole-token rule: X and 0 cannot be combined with other selections
if "!HAS_X!"=="1" if !token_count! NEQ 1 (
    echo.
    echo [ERROR] "X" cannot be combined with other selections.
    echo.
    del "%TEMP_PROJECTS%" 2>nul
    pause
    goto clear_project_indexes
)
if "!HAS_ZERO!"=="1" if !token_count! NEQ 1 (
    echo.
    echo [ERROR] "0" cannot be combined with other selections.
    echo.
    del "%TEMP_PROJECTS%" 2>nul
    pause
    goto clear_project_indexes
)

REM Sole-token short-circuits: combination guards above ensure token_count==1 here
if "!HAS_ZERO!"=="1" goto :cancel_and_return
if "!HAS_X!"=="1" (
    del "%TEMP_PROJECTS%" 2>nul
    goto clear_all_indices
)

REM Resolve selected tokens against project list -> TEMP_SELECTED
set "TEMP_SELECTED=%TEMP%\mcp_projects_selected.txt"
del "%TEMP_SELECTED%" 2>nul
set "invalid_tokens="
set "valid_count=0"

REM Iterate the deduped token set so repeats like "1,1,3" process each index once
for %%t in (!dedup_choice!) do (
    set "matched=0"
    for /f "usebackq tokens=1,2,3,4,5,6 delims=|" %%a in ("%TEMP_PROJECTS%") do (
        if "%%a"=="%%t" (
            >> "%TEMP_SELECTED%" echo %%a^|%%b^|%%c^|%%d^|%%e^|%%f
            set "matched=1"
            set /a valid_count+=1
        )
    )
    if "!matched!"=="0" set "invalid_tokens=!invalid_tokens! %%t"
)

del "%TEMP_PROJECTS%" 2>nul

if defined invalid_tokens echo [WARNING] Ignoring invalid selection(s):!invalid_tokens!
if !valid_count! EQU 0 (
    echo [ERROR] No valid selections.
    del "%TEMP_SELECTED%" 2>nul
    echo.
    pause
    goto project_management_menu
)

echo.
echo [WARNING] You are about to clear the following indices:
for /f "usebackq tokens=1,2,3,4,5,6 delims=|" %%a in ("%TEMP_SELECTED%") do (
    echo   %%a. %%b [%%e %%fd]
    echo      Hash: %%d
)
echo.
set "confirm_delete="
set "expected_confirm=y"
set "confirm_prompt=Are you sure? (y/N): "
if !valid_count! GTR 1 (
    set "expected_confirm=YES"
    set "confirm_prompt=Type YES to confirm clearing !valid_count! indices: "
)
set /p confirm_delete=!confirm_prompt!
if /i not "!confirm_delete!"=="!expected_confirm!" goto :cancel_and_return

REM Check if MCP server is running (once, before the loop)
netstat -an 2>nul | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo.
    echo [WARNING] MCP Server detected running on port 8765
    echo.
    echo [RECOMMENDED] Use MCP tool for safe deletion:
    echo   /delete_project "[project path]"
    echo.
    echo Direct deletion may fail due to database locks.
    echo.
    set "continue_choice="
    set /p continue_choice="Continue with direct deletion anyway? (y/N): "
    if /i not "!continue_choice!"=="y" goto :cancel_and_return
    echo.
)

echo [WARNING] Make sure the MCP server is NOT running
echo [WARNING] Close Claude Code or any processes using this project
echo.
pause

set "TEMP_FAIL=%TEMP%\mcp_fail_list.txt"
del "%TEMP_FAIL%" 2>nul
set "success_count=0"
set "fail_count=0"

for /f "usebackq tokens=1,2,3,4,5,6 delims=|" %%a in ("%TEMP_SELECTED%") do (
    call :delete_one_index "%%a" "%%b" "%%c" "%%d" "%%e" "%%f"
    if "!LAST_RESULT!"=="0" (
        set /a success_count+=1
    ) else (
        set /a fail_count+=1
        >> "%TEMP_FAIL%" echo   - %%b [%%e %%fd]: !LAST_REASON!
    )
)

del "%TEMP_SELECTED%" 2>nul
goto clear_project_indexes_summary

:delete_one_index
set "PROJECT_NAME=%~2"
set "PROJECT_PATH=%~3"
set "PROJECT_HASH=%~4"
set "MODEL_SLUG=%~5"
set "MODEL_DIM=%~6"
set "LAST_RESULT=0"
set "LAST_REASON="

echo.
echo [INFO] Clearing index for %PROJECT_NAME% [%MODEL_SLUG% %MODEL_DIM%d]...
echo.

REM Clear the index directory via path-safe helper (validates hash before rmtree)
".\.venv\Scripts\python.exe" tools\safe_clear_index.py project "%PROJECT_HASH%" 2>nul
set "INDEX_RESULT=!ERRORLEVEL!"

REM Auto-retry once (no prompt inside the loop). Tentatively attribute to
REM rmtree error; if the dir still exists after the retry, it's a genuine lock.
if "!INDEX_RESULT!" NEQ "0" (
    set "LAST_REASON=rmtree error"
    echo [WARN] First rmtree failed; auto-retrying with ignore_errors...
    timeout /t 3 /nobreak >nul
    ".\.venv\Scripts\python.exe" tools\safe_clear_index.py project "%PROJECT_HASH%" --retry
    REM Verify via storage_manager (honors custom STORAGE_DIR), not hardcoded %USERPROFILE%
    ".\.venv\Scripts\python.exe" -c "from mcp_server.storage_manager import get_storage_dir; import sys; sys.exit(1 if (get_storage_dir() / 'projects' / '%PROJECT_HASH%').exists() else 0)"
    if errorlevel 1 (
        set "INDEX_RESULT=1"
        set "LAST_REASON=locked"
        echo [HINT] Index file is held by a running process.
        echo [HINT] Use /delete_project "%PROJECT_PATH%" from Claude Code, or stop the MCP server and retry.
    ) else (
        echo [OK] Force cleanup successful
        set "INDEX_RESULT=0"
        set "LAST_REASON="
    )
)

REM Clear the Merkle snapshot (matching model/dimension only)
set "CGW_PROJ_PATH=%PROJECT_PATH%"
".\.venv\Scripts\python.exe" -c "import os; project_hash = '%PROJECT_HASH%'; parts = project_hash.rsplit('_', 2); model_slug = parts[-2]; dimension = int(parts[-1].rstrip('d')); from merkle.snapshot_manager import SnapshotManager; sm = SnapshotManager(); deleted = sm.delete_snapshot_by_slug(os.environ['CGW_PROJ_PATH'], model_slug, dimension); print(f'Snapshot: cleared {deleted} files ({model_slug} {dimension}d)')" 2>&1
set "SNAPSHOT_RESULT=!ERRORLEVEL!"

if "!INDEX_RESULT!"=="0" (
    if "!SNAPSHOT_RESULT!"=="0" (
        echo [OK] %PROJECT_NAME% cleared
        echo [OK] Merkle snapshot cleared
    ) else (
        echo [OK] Index cleared, snapshot partial ^(non-critical^)
    )
    REM Reset project selection if this was the last index for this path.
    REM stderr intentionally NOT suppressed: happy path is silent (print is gated by the if),
    REM so any traceback here signals a real bug (API drift, missing import) worth surfacing.
    ".\.venv\Scripts\python.exe" tools\reset_selection_if_orphaned.py
    set "LAST_RESULT=0"
) else (
    echo [ERROR] Failed to clear %PROJECT_NAME%
    set "LAST_RESULT=1"
    if not defined LAST_REASON set "LAST_REASON=unknown"
)
set "CGW_PROJ_PATH="
exit /b

REM :clear_project_indexes_summary consumes vars set in :clear_project_indexes:
REM   success_count, fail_count, valid_count, invalid_tokens, TEMP_FAIL
:clear_project_indexes_summary
echo.
echo === Clear Summary ===
echo   Cleared: !success_count! of !valid_count!
if !fail_count! GTR 0 (
    echo   Failed:  !fail_count!
    echo.
    type "%TEMP_FAIL%"
    echo.
    echo [SOLUTION] If MCP server is running: /delete_project "[path]"
    echo Repair tool: scripts\batch\repair_installation.bat
)
del "%TEMP_FAIL%" 2>nul
if defined invalid_tokens echo   Skipped invalid tokens:!invalid_tokens!
echo.
echo Press any key to return to the menu...
pause >nul
goto project_management_menu

:cancel_and_return
if defined TEMP_PROJECTS if exist "%TEMP_PROJECTS%" del "%TEMP_PROJECTS%" 2>nul
if defined TEMP_SELECTED if exist "%TEMP_SELECTED%" del "%TEMP_SELECTED%" 2>nul
goto project_management_menu

:clear_all_indices
echo.
echo === Remove All Indices ===
echo.
echo [WARNING] This will delete ALL indexed projects and reset your configuration.
echo.
set "confirm_all="
set /p confirm_all="Are you ABSOLUTELY sure? Type 'YES' to confirm: "

if not defined confirm_all goto project_management_menu
if "!confirm_all!"=="" goto project_management_menu
if /i not "!confirm_all!"=="YES" (
    echo.
    echo [INFO] Operation cancelled
    pause
    goto project_management_menu
)

REM Clear all indices
echo.
echo [INFO] Clearing all project indices...
echo.

REM Delete all project directories via path-safe helper
".\.venv\Scripts\python.exe" tools\safe_clear_index.py all
set "CLEAR_RESULT=!ERRORLEVEL!"

REM Clear all Merkle snapshots
".\.venv\Scripts\python.exe" -c "from merkle.snapshot_manager import SnapshotManager; sm = SnapshotManager(); deleted = sm.clear_all_snapshots(); print(f'[OK] All Merkle snapshots cleared ({deleted} files)')" 2>&1
set "SNAPSHOT_RESULT=!ERRORLEVEL!"

REM Clear current project selection
".\.venv\Scripts\python.exe" -c "from mcp_server.project_persistence import clear_project_selection; clear_project_selection(); print('[OK] Current project reset to None')" 2>nul
set "SELECTION_RESULT=!ERRORLEVEL!"

echo.
if "!CLEAR_RESULT!"=="0" (
    echo [OK] All indices have been removed
    echo [INFO] You can now re-index projects via: Project Management ^> Index New Project
) else (
    echo [ERROR] Failed to clear all indices
    echo [INFO] Some files may be locked. Close Claude Code and try again.
)
echo.
echo Press any key to return to the menu...
pause >nul
goto project_management_menu

:storage_stats
echo.
echo === Storage Statistics ===
echo.
".\.venv\Scripts\python.exe" -c "from mcp_server.storage_manager import get_storage_dir; from pathlib import Path; import os; storage = get_storage_dir(); total_size = sum(f.stat().st_size for f in storage.rglob('*') if f.is_file()) // (1024**2); project_count = len(list((storage / 'projects').glob('*/project_info.json'))); index_count = len(list(storage.glob('projects/*/index/code.index'))); print(f'Storage Location: {storage}'); print(f'Total Size: {total_size} MB'); print(f'Indexed Projects: {project_count}'); print(f'Active Indexes: {index_count}'); models_size = sum(f.stat().st_size for f in (storage / 'models').rglob('*') if f.is_file()) // (1024**2) if (storage / 'models').exists() else 0; print(f'Model Cache: {models_size} MB')" 2>nul
if errorlevel 1 (
    echo [ERROR] Could not retrieve storage statistics
)
echo.
echo Press any key to return to the menu...
pause >nul
goto project_management_menu

:switch_to_project
echo.
echo === Switch to Project ===
echo.
echo Select a project to switch to for semantic code search.
echo This will change the active project for all search operations.
echo.

REM Get project selection
call :select_indexed_project "switch to"
if errorlevel 1 goto project_management_menu

echo.
echo [INFO] Switching to: %SELECTED_PROJECT_NAME%
echo [INFO] Path: %SELECTED_PROJECT_PATH%
echo.

".\.venv\Scripts\python.exe" tools\switch_project_helper.py --path "%SELECTED_PROJECT_PATH%"
echo.
echo Press any key to return to the menu...
pause >nul
goto project_management_menu

REM Installation & Setup Functions
:run_installer
echo.
echo [INFO] Running Windows Installer...
call install-windows.cmd
pause
goto menu_restart

:verify_install
echo.
echo [INFO] Running installation verification...
set "VERIFY_PERSISTENT_MODE=1"
call verify-installation.cmd
set "VERIFY_PERSISTENT_MODE="
goto menu_restart

:configure_claude
echo.
echo [INFO] Configuring Claude Code integration...
call scripts\batch\manual_configure.bat
if "!ERRORLEVEL!" neq "0" (
    echo [ERROR] Configuration failed
) else (
    echo [OK] Claude Code configured
)
pause
goto menu_restart

:check_system
echo.
echo [INFO] System Information:
call :show_detailed_status
pause
goto menu_restart

REM Search Configuration Functions
:view_config
echo.
echo [INFO] Current Search Configuration:
if exist ".venv\Scripts\python.exe" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_search_config, MODEL_REGISTRY; config = get_search_config(); model = config.embedding.model_name; specs = MODEL_REGISTRY.get(model, {}); model_short = model.split('/')[-1]; dim = specs.get('dimension', 768); vram = specs.get('vram_gb', '?'); model_display = f'{model_short} ({dim}d, {vram})'; reranker_model_short = config.reranker.model_name.split('/')[-1] if config.reranker.enabled else 'N/A'; print(f'  Embedding Model: {model_display}'); print(); print('  Search Mode:', config.search_mode.default_mode); print('    Hybrid Search:', 'Enabled' if config.search_mode.enable_hybrid else 'Disabled'); print('      BM25 Weight:', config.search_mode.bm25_weight); print('      Dense Weight:', config.search_mode.dense_weight); print('    Parallel Search:', 'Enabled' if config.performance.use_parallel_search else 'Disabled'); print(); print('  Neural Reranker:', 'Enabled' if config.reranker.enabled else 'Disabled'); print(f'    Model: {reranker_model_short}'); print(f'    Reranker Top-K: {config.reranker.top_k_candidates}'); print(); print('  Entity Tracking:', 'Enabled' if config.performance.enable_entity_tracking else 'Disabled'); print('    Import Context:', 'Enabled' if config.embedding.enable_import_context else 'Disabled'); print('    Class Context:', 'Enabled' if config.embedding.enable_class_context else 'Disabled'); print('    File Summaries:', 'Enabled' if config.chunking.enable_file_summaries else 'Disabled'); print(); print('  Chunking Settings:'); print('    Large Node Splitting:', 'Enabled' if config.chunking.enable_large_node_splitting else 'Disabled'); print(f'    Max Chunk Lines: {config.chunking.max_chunk_lines}'); print(f'    Split Size Method: {config.chunking.split_size_method}'); print(f'    Max Split Chars: {config.chunking.max_split_chars}'); print(f'    Sizing Mode: {config.chunking.sizing_mode}'); print(f'    Adaptive Max Multiplier: {config.chunking.adaptive_multiplier_max}'); print(f'    Adaptive Min Multiplier: {config.chunking.adaptive_multiplier_min}'); print(f'    Max Complexity Cap: {config.chunking.max_complexity_cap}'); print(); print('  Performance:'); print(f'    Prefer GPU: {config.performance.prefer_gpu}'); print(f'    Auto-Reindex: {\"Enabled\" if config.performance.enable_auto_reindex else \"Disabled\"}'); print(f'      Max Age: {config.performance.max_index_age_minutes} minutes'); print(f'    VRAM Limit: {int(config.performance.vram_limit_fraction * 100)}%%'); print(f'    RAM Fallback: {\"On\" if config.performance.allow_ram_fallback else \"Off\"}'); print(); print('  Output Format:', config.output.format); g = config.graph_enhanced; print(); print('  Output ^& Ranking Enhancements:'); print('    Source-Position Ordering:', 'Enabled' if config.output.source_order_output else 'Disabled'); print('    Centrality BM25 Boost:', 'Enabled' if g.centrality_bm25_boost else 'Disabled'); print(f'      Boost Threshold: {g.centrality_boost_threshold}'); print(f'      Boost Factor: {g.centrality_boost_factor}'); print(f'      Boost Cap: {g.centrality_boost_cap}')"
    if "!ERRORLEVEL!" neq "0" (
        echo Error loading configuration
        echo Using defaults: hybrid mode, BM25=0.35, Dense=0.65
    )
) else (
    echo Python environment not available
    echo Default configuration:
    echo   Search Mode: hybrid
    echo   BM25 Weight: 0.35
    echo   Dense Weight: 0.65
)
pause
goto search_config_menu

:set_search_mode
echo.
echo Available Search Modes:
echo   1. Hybrid ^(BM25 + Semantic, Recommended^)
echo   2. Semantic Only ^(Dense vector search^)
echo   3. BM25 Only ^(Text-based search^)
echo   4. Auto ^(Intent-driven mode selection^)
echo   0. Back to Search Mode Configuration
echo.
set "mode_choice="
set /p mode_choice="Select mode (0-4): "

REM Handle empty input or back option
if not defined mode_choice goto search_mode_menu
if "!mode_choice!"=="" goto search_mode_menu
if "!mode_choice!"=="0" goto search_mode_menu

set "SEARCH_MODE="
if "!mode_choice!"=="1" set "SEARCH_MODE=hybrid"
if "!mode_choice!"=="2" set "SEARCH_MODE=semantic"
if "!mode_choice!"=="3" set "SEARCH_MODE=bm25"
if "!mode_choice!"=="4" set "SEARCH_MODE=auto"

if defined SEARCH_MODE (
    echo [INFO] Setting search mode to: !SEARCH_MODE!
    REM Persist to config file via Python
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.search_mode.default_mode = '!SEARCH_MODE!'; cfg.search_mode.enable_hybrid = '!SEARCH_MODE!' in ('hybrid', 'auto'); mgr.save_config(cfg); print('[OK] Search mode saved to config file')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
        set "CLAUDE_SEARCH_MODE=!SEARCH_MODE!"
        echo [INFO] Set as environment variable for this session only
    ) else (
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
) else (
    echo [ERROR] Invalid choice
)
pause
goto search_mode_menu

:set_weights
echo.
echo [INFO] Configure search weights ^(must sum to 1.0^)
echo.
REM Show current values from config
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print(f'   Current: BM25={cfg.search_mode.bm25_weight}, Dense={cfg.search_mode.dense_weight}')" 2>nul
if errorlevel 1 echo    Current: BM25=0.35, Dense=0.65 ^(default^)
echo.
set "bm25_weight="
set /p bm25_weight="Enter BM25 weight (0.0-1.0, or press Enter to cancel): "

REM Handle empty input - cancel and go back
if not defined bm25_weight goto search_mode_menu
if "!bm25_weight!"=="" goto search_mode_menu

set "dense_weight="
set /p dense_weight="Enter Dense weight (0.0-1.0, or press Enter to cancel): "

REM Handle empty input - cancel and go back
if not defined dense_weight goto search_mode_menu
if "!dense_weight!"=="" goto search_mode_menu

echo [INFO] Saving weights - BM25: %bm25_weight%, Dense: %dense_weight%
REM Persist to config file via Python
".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.search_mode.bm25_weight = float('%bm25_weight%'); cfg.search_mode.dense_weight = float('%dense_weight%'); mgr.save_config(cfg); print('[OK] Weights saved to config file')" 2>nul
if errorlevel 1 (
    echo [ERROR] Failed to save configuration
    set "CLAUDE_BM25_WEIGHT=%bm25_weight%"
    set "CLAUDE_DENSE_WEIGHT=%dense_weight%"
    echo [INFO] Set as environment variables for this session only
) else (
    REM Notify running MCP server to reload config
    ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
)
pause
goto search_mode_menu

:select_embedding_model
goto quick_model_switch

:configure_parallel_search
echo.
echo === Configure Parallel Search ===
echo.
echo Parallel search executes BM25 and Dense vector search simultaneously.
echo.
echo NOTE: Hybrid search combines two search methods:
echo   - BM25: Keyword/text matching ^(fast, precise for exact terms^)
echo   - Dense: Semantic vector search ^(understands meaning/context^)
echo.
echo When Parallel Search is:
echo   - Enabled: Both run at the same time ^(faster, ~15-30ms savings^)
echo   - Disabled: Run sequentially ^(lower CPU/GPU usage^)
echo.
echo Recommendation: Keep ENABLED unless you have resource constraints.
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Parallel Search:', 'Enabled' if cfg.performance.use_parallel_search else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable Parallel Search
echo   2. Disable Parallel Search
echo   0. Back to Search Mode Configuration
echo.
set "parallel_choice="
set /p parallel_choice="Select option (0-2): "

if not defined parallel_choice goto search_mode_menu
if "!parallel_choice!"=="" goto search_mode_menu
if "!parallel_choice!"=="0" goto search_mode_menu

if "!parallel_choice!"=="1" (
    echo.
    echo [INFO] Enabling parallel search...
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.performance.use_parallel_search = True; mgr.save_config(cfg); print('[OK] Parallel search enabled and saved')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    )
)
if "!parallel_choice!"=="2" (
    echo.
    echo [INFO] Disabling parallel search...
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.performance.use_parallel_search = False; mgr.save_config(cfg); print('[OK] Parallel search disabled and saved')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    )
)

if not "!parallel_choice!"=="1" if not "!parallel_choice!"=="2" (
    echo [ERROR] Invalid choice. Please select 0-2.
)
pause
goto search_mode_menu

:configure_gpu_acceleration
echo.
echo === Configure GPU Acceleration ===
echo.
echo This controls dynamic embedding-batch-size sizing, not the compute device.
echo CUDA is used whenever available either way.
echo.
echo When GPU acceleration is:
echo   - Preferred: Batch size is derived from measured free VRAM each run
echo   - Not Preferred: The fixed embedding batch size is used instead
echo.
echo Recommendation: Keep ENABLED if you have a CUDA-capable GPU.
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Prefer GPU:', 'True' if cfg.performance.prefer_gpu else 'False')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable GPU Acceleration
echo   2. Disable GPU Acceleration
echo   0. Back to Performance Settings
echo.
set "gpu_choice="
set /p gpu_choice="Select option (0-2): "

if not defined gpu_choice goto performance_settings_menu
if "!gpu_choice!"=="" goto performance_settings_menu
if "!gpu_choice!"=="0" goto performance_settings_menu

if "!gpu_choice!"=="1" (
    echo.
    echo [INFO] Enabling GPU acceleration...
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.performance.prefer_gpu = True; mgr.save_config(cfg); print('[OK] GPU acceleration enabled and saved')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Embedding batch size will be sized from measured free VRAM
    )
)
if "!gpu_choice!"=="2" (
    echo.
    echo [INFO] Disabling GPU acceleration...
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.performance.prefer_gpu = False; mgr.save_config(cfg); print('[OK] GPU acceleration disabled and saved')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Fixed embedding batch size will be used ^(CUDA still used if available^)
    )
)

if not "!gpu_choice!"=="1" if not "!gpu_choice!"=="2" (
    echo [ERROR] Invalid choice. Please select 0-2.
)
pause
goto performance_settings_menu

:configure_reranker
echo.
echo === Configure Neural Reranker ===
echo.
echo Neural Reranker uses a cross-encoder model to re-score search results.
echo This improves search quality by 15-25%% for complex queries.
echo.
echo Requirements:
echo   - GPU with ^>= 2GB VRAM ^(auto-disabled on insufficient VRAM^)
echo   - Additional latency: +150-300ms per search
echo.
echo [NOTE] The per-project override probe may overwrite "Neural Reranker" after a
echo full re-index if a rule fires ^(kind=override, ADR-0014^) - a manual change here
echo can be reverted at the next full re-index.
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Neural Reranker:', 'Enabled' if cfg.reranker.enabled else 'Disabled'); print('  Model:', cfg.reranker.model_name); print('  Top-K Candidates:', cfg.reranker.top_k_candidates)" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable Neural Reranker
echo   2. Disable Neural Reranker
echo   3. Set Top-K Candidates ^(rerank limit^)
echo   4. Select Reranker Model
echo   0. Back to Search Configuration
echo.
set "reranker_choice="
set /p reranker_choice="Select option (0-4): "

if not defined reranker_choice goto search_config_menu
if "!reranker_choice!"=="" goto search_config_menu
if "!reranker_choice!"=="0" goto search_config_menu

if "!reranker_choice!"=="1" (
    echo.
    echo [INFO] Enabling neural reranker...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.enabled = True; mgr.save_config(cfg); print('[OK] Neural reranker enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!reranker_choice!"=="2" (
    echo.
    echo [INFO] Disabling neural reranker...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.enabled = False; mgr.save_config(cfg); print('[OK] Neural reranker disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!reranker_choice!"=="3" (
    echo.
    set "top_k="
    set /p top_k="Enter Top-K candidates (5-100, default 50): "
    if defined top_k (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.top_k_candidates = int('!top_k!'); mgr.save_config(cfg); print('[OK] Top-K set to !top_k!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            REM Notify running MCP server to reload config
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
)
if "!reranker_choice!"=="4" (
    echo.
    echo === Select Reranker Model ===
    echo.
    echo Pick based on available GPU VRAM and how much search latency you can spend for quality.
    echo Benchmarked on this project's SSCG golden-query set:
    echo.
    echo   1. GTE Reranker ^(Alibaba-NLP/gte-reranker-modernbert-base^)  [DEFAULT]
    echo      Best for: 6GB+ VRAM, fastest option, lowest footprint
    echo      ~0.3GB VRAM, ~190ms/search, MRR 0.75
    echo.
    echo   2. Qwen3 Reranker ^(Qwen/Qwen3-Reranker-0.6B^)
    echo      Best for: 8GB+ VRAM, balanced quality/speed, LLM-based scoring
    echo      ~1.5GB VRAM, ~335ms/search, MRR 0.75
    echo.
    echo   3. Jina Reranker v3 ^(jinaai/jina-reranker-v3^)
    echo      Best for: 12GB+ VRAM, best quality, code-optimized listwise reranking
    echo      ~1.5GB base VRAM ^(grows with candidate count, up to ~10GB^), ~750ms/search, MRR 0.85
    echo      License: CC-BY-NC-4.0 ^(non-commercial^)
    echo.
    echo   0. Cancel
    echo.
    set "model_sel="
    set /p model_sel="Select model (0-3): "

    if "!model_sel!"=="1" (
        echo.
        echo [INFO] Setting reranker to GTE...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.model_name = 'Alibaba-NLP/gte-reranker-modernbert-base'; mgr.save_config(cfg); print('[OK] Reranker set to GTE (gte-reranker-modernbert-base)')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            REM Notify running MCP server to reload config
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    if "!model_sel!"=="2" (
        echo.
        echo [INFO] Setting reranker to Qwen3 Generative...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.model_name = 'Qwen/Qwen3-Reranker-0.6B'; mgr.save_config(cfg); print('[OK] Reranker set to Qwen3 Generative (Qwen3-Reranker-0.6B)')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            REM Notify running MCP server to reload config
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    if "!model_sel!"=="3" (
        echo.
        echo [INFO] Setting reranker to Jina v3...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.reranker.model_name = 'jinaai/jina-reranker-v3'; mgr.save_config(cfg); print('[OK] Reranker set to Jina v3 (jina-reranker-v3)')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            REM Notify running MCP server to reload config
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
)

if not "!reranker_choice!"=="1" if not "!reranker_choice!"=="2" if not "!reranker_choice!"=="3" if not "!reranker_choice!"=="4" (
    echo [ERROR] Invalid choice. Please select 0-4.
)
pause
goto search_config_menu

:performance_settings_menu
echo.
echo === Performance Settings ===
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Prefer GPU:', 'True' if cfg.performance.prefer_gpu else 'False'); print('  Auto-Reindex:', 'Enabled' if cfg.performance.enable_auto_reindex else 'Disabled'); print('    Max Age:', cfg.performance.max_index_age_minutes, 'minutes'); print(f'  VRAM Limit: {cfg.performance.vram_limit_fraction:.0%%}'); print('  RAM Fallback:', 'On' if cfg.performance.allow_ram_fallback else 'Off')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Configure GPU Acceleration   - Prefer GPU for embeddings/search
echo   2. Configure Auto-Reindex       - Auto-refresh when index is stale
echo   3. Configure GPU Memory         - VRAM limits and shared memory options
echo   0. Back to Search Configuration
echo.
set "perf_choice="
set /p perf_choice="Select option (0-3): "

REM Handle empty input gracefully
if not defined perf_choice (
    cls
    goto performance_settings_menu
)
if "!perf_choice!"=="" (
    cls
    goto performance_settings_menu
)

if "!perf_choice!"=="1" goto configure_gpu_acceleration
if "!perf_choice!"=="2" goto configure_auto_reindex
if "!perf_choice!"=="3" goto configure_gpu_memory
if "!perf_choice!"=="0" goto search_config_menu

echo [ERROR] Invalid choice. Please select 0-3.
pause
cls
goto performance_settings_menu

:configure_auto_reindex
echo.
echo === Configure Auto-Reindex ===
echo.
echo Auto-reindex automatically refreshes the index when it becomes stale.
echo This prevents searching outdated code without manual reindexing.
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Auto-Reindex:', 'Enabled' if cfg.performance.enable_auto_reindex else 'Disabled'); print('  Max Age:', cfg.performance.max_index_age_minutes, 'minutes')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable Auto-Reindex
echo   2. Disable Auto-Reindex
echo   3. Set Max Age ^(minutes^)
echo   0. Back to Performance Settings
echo.
set "auto_reindex_choice="
set /p auto_reindex_choice="Select option (0-3): "

if not defined auto_reindex_choice goto performance_settings_menu
if "!auto_reindex_choice!"=="" goto performance_settings_menu
if "!auto_reindex_choice!"=="0" goto performance_settings_menu

if "!auto_reindex_choice!"=="1" (
    echo.
    echo [INFO] Enabling auto-reindex...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_auto_reindex = True; mgr.save_config(cfg); print('[OK] Auto-reindex enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!auto_reindex_choice!"=="2" (
    echo.
    echo [INFO] Disabling auto-reindex...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_auto_reindex = False; mgr.save_config(cfg); print('[OK] Auto-reindex disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!auto_reindex_choice!"=="3" (
    echo.
    set "max_age="
    set /p max_age="Enter Max Age in minutes (0.01-1440, default 60): "
    if defined max_age (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.max_index_age_minutes = float('!max_age!'); mgr.save_config(cfg); print('[OK] Max age set to !max_age! minutes')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            REM Notify running MCP server to reload config
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
)

if not "!auto_reindex_choice!"=="1" if not "!auto_reindex_choice!"=="2" if not "!auto_reindex_choice!"=="3" (
    echo [ERROR] Invalid choice. Please select 0-3.
)
pause
goto performance_settings_menu

:configure_gpu_memory
echo.
echo === GPU Memory Configuration ===
echo.
echo [NOTE] The per-project override probe may overwrite "VRAM Limit" after a full
echo re-index if a rule fires ^(kind=override, ADR-0014^) - a manual change here can
echo be reverted at the next full re-index.
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print(f'  VRAM Limit: {cfg.performance.vram_limit_fraction:.0%%}'); print('  RAM Fallback:', 'On' if cfg.performance.allow_ram_fallback else 'Off')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Adjust VRAM Limit          - Set hard ceiling (70-95%%)
echo   2. Configure RAM Fallback     - Enable system RAM spillover (slower)
echo   0. Back to Performance Settings
echo.
set "gpu_mem_choice="
set /p gpu_mem_choice="Select option (0-2): "

if not defined gpu_mem_choice goto performance_settings_menu
if "!gpu_mem_choice!"=="" goto performance_settings_menu
if "!gpu_mem_choice!"=="0" goto performance_settings_menu

if "!gpu_mem_choice!"=="1" goto configure_vram_limit
if "!gpu_mem_choice!"=="2" goto configure_shared_memory

echo [ERROR] Invalid choice. Please select 0-2.
pause
cls
goto configure_gpu_memory

:configure_vram_limit
echo.
echo === Adjust VRAM Limit ===
echo.
echo Sets the hard ceiling for dedicated VRAM usage.
echo   70%% = Extra safety margin
echo   80%% = Default (recommended)
echo   90%% = Maximum VRAM (higher OOM risk)
echo   95%% = Aggressive (use with shared memory enabled)
echo.
echo   1. 70%% (Conservative)
echo   2. 80%% (Default)
echo   3. 85%% (Moderate)
echo   4. 90%% (Aggressive)
echo   5. 95%% (Maximum)
echo   0. Back to GPU Memory
echo.
set "vram_limit_choice="
set /p vram_limit_choice="Select option (0-5): "

if not defined vram_limit_choice goto configure_gpu_memory
if "!vram_limit_choice!"=="" goto configure_gpu_memory
if "!vram_limit_choice!"=="0" goto configure_gpu_memory

set "vram_value="
if "!vram_limit_choice!"=="1" set "vram_value=0.70"
if "!vram_limit_choice!"=="2" set "vram_value=0.80"
if "!vram_limit_choice!"=="3" set "vram_value=0.85"
if "!vram_limit_choice!"=="4" set "vram_value=0.90"
if "!vram_limit_choice!"=="5" set "vram_value=0.95"

if defined vram_value (
    echo.
    echo [INFO] Setting VRAM limit to !vram_value!...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.vram_limit_fraction = !vram_value!; mgr.save_config(cfg); print('[OK] VRAM limit set to !vram_value!')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] MCP server restart required for this setting to take effect
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
) else (
    echo [ERROR] Invalid choice. Please select 0-5.
)
pause
goto configure_gpu_memory

:configure_shared_memory
echo.
echo === RAM Fallback Configuration ===
echo.
echo When enabled, PyTorch can spill to system RAM when VRAM is full.
echo This is SLOWER but prevents OOM errors on 8GB VRAM laptops.
echo.
echo   1. Enable (Reliable, slower - for 8GB VRAM)
echo   2. Disable (Fast, may OOM - for 10GB+ VRAM)
echo   0. Back to GPU Memory
echo.
set "shared_mem_choice="
set /p shared_mem_choice="Select option (0-2): "

if not defined shared_mem_choice goto configure_gpu_memory
if "!shared_mem_choice!"=="" goto configure_gpu_memory
if "!shared_mem_choice!"=="0" goto configure_gpu_memory

if "!shared_mem_choice!"=="1" (
    echo.
    echo [INFO] Enabling shared memory spillover...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.allow_ram_fallback = True; mgr.save_config(cfg); print('[OK] RAM fallback enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] MCP server restart required for this setting to take effect
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!shared_mem_choice!"=="2" (
    echo.
    echo [INFO] Disabling shared memory spillover...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.allow_ram_fallback = False; mgr.save_config(cfg); print('[OK] RAM fallback disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] MCP server restart required for this setting to take effect
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)

if not "!shared_mem_choice!"=="1" if not "!shared_mem_choice!"=="2" (
    echo [ERROR] Invalid choice. Please select 0-2.
)
pause
goto configure_gpu_memory

:toggle_shared_memory
cls
".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); new_val = not cfg.performance.allow_ram_fallback; cfg.performance.allow_ram_fallback = new_val; mgr.save_config(cfg)" 2>nul
if errorlevel 1 (
    echo [ERROR] Failed to toggle shared memory
)
goto start

:toggle_semantic_intent
cls
".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); new_val = not cfg.intent.semantic_enabled; cfg.intent.semantic_enabled = new_val; mgr.save_config(cfg); print('Semantic Intent:', 'Enabled' if new_val else 'Disabled')" 2>nul
if errorlevel 1 (
    echo [ERROR] Failed to toggle semantic intent
)
pause
goto search_mode_menu

:set_default_k
echo.
echo [INFO] Configure default K ^(results returned per search, before rerank/expansion^)
echo.
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('   Current:', cfg.search_mode.default_k)" 2>nul
if errorlevel 1 echo    Current: 4 ^(default^)
echo.
set "default_k_val="
set /p default_k_val="Enter default K (1-50, or press Enter to cancel): "

REM Handle empty input - cancel and go back
if not defined default_k_val goto search_mode_menu
if "!default_k_val!"=="" goto search_mode_menu

".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, SearchModeConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = int('!default_k_val!'); err = validate_field_value(SearchModeConfig, 'default_k', val); assert err is None, err; cfg.search_mode.default_k = val; mgr.save_config(cfg); print('[OK] Default K updated to !default_k_val!')" 2>nul
if errorlevel 1 (
    echo [ERROR] Failed to save configuration. Please enter a valid number between 1 and 50.
) else (
    REM Notify running MCP server to reload config
    ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
)
pause
goto search_mode_menu

:quick_model_switch
echo.
echo === Quick Model Switch ===
echo.
echo Current Settings:
if exist ".venv\Scripts\python.exe" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_search_config, MODEL_REGISTRY; cfg = get_search_config(); model = cfg.embedding.model_name; specs = MODEL_REGISTRY.get(model, {}); dim = specs.get('dimension', 768); vram = specs.get('vram_gb', '?'); print(f'  Model: {model} ({dim}d, {vram})')" 2>nul
) else (
    echo   Model: BAAI/bge-m3 ^(default, 1024d, 1-1.5GB^)
)
echo.
echo Choose by your GPU VRAM:
echo.
echo   [8GB VRAM] ^(RTX 3060, RTX 4060 Laptop, GTX 1080^)
echo   1. BGE-M3 ^(1024d, 1-1.5GB^) [DEFAULT]
echo      Production-validated, optimal for hybrid search; shipped default in the example config
echo.
echo   2. F2LLM-v2-330M ^(896d, ~0.7GB^) [RECOMMENDED 8GB]
echo      Laptop A/B 2026-10-08 ^(ADR-0084^): MRR 0.7047 / R@20 0.8199 SSCG 63q vs BGE-M3 0.7000 / 0.8040
echo.
echo   3. EmbeddingGemma ^(768d, ~1.2GB^)
echo      Lightweight general-purpose
echo.
echo   [12GB+ VRAM] ^(RTX 3080+, RTX 4070+, RTX 4090^)
echo   4. Qwen3-Embedding-0.6B ^(1024d, 2.3GB^)
echo      Qwen3-0.6B-based embedding model
echo.
echo   5. F2LLM-v2-0.6B ^(1024d, 2.2GB^) [RECOMMENDED 12GB+]
echo      MRR 0.8419 SSCG 63q canon ^(2026-09-01^); +0.026 vs Qwen3-0.6B in A/B
echo.
echo   0. Back to Main Menu
echo.
set "model_choice="
set /p model_choice="Select model (0-5): "

REM Handle empty input or back
if not defined model_choice goto menu_restart
if "!model_choice!"=="" goto menu_restart
if "!model_choice!"=="0" goto menu_restart

REM Map choices to model names
set "SELECTED_MODEL="
if "!model_choice!"=="1" set "SELECTED_MODEL=BAAI/bge-m3"
if "!model_choice!"=="2" set "SELECTED_MODEL=codefuse-ai/F2LLM-v2-330M"
if "!model_choice!"=="3" set "SELECTED_MODEL=google/embeddinggemma-300m"
if "!model_choice!"=="4" set "SELECTED_MODEL=Qwen/Qwen3-Embedding-0.6B"
if "!model_choice!"=="5" set "SELECTED_MODEL=codefuse-ai/F2LLM-v2-0.6B"

REM Perform model switch
if defined SELECTED_MODEL (
    echo.
    echo [INFO] Switching to: !SELECTED_MODEL!
    echo.

    REM Use Python to switch model
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager, MODEL_REGISTRY; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.embedding.model_name = '!SELECTED_MODEL!'; cfg.embedding.dimension = MODEL_REGISTRY['!SELECTED_MODEL!']['dimension']; mgr.save_config(cfg); print('[OK] Model switched successfully'); print(f'[INFO] Dimension: {MODEL_REGISTRY[\"!SELECTED_MODEL!\"][\"dimension\"]}d'); print(f'[INFO] VRAM: {MODEL_REGISTRY[\"!SELECTED_MODEL!\"][\"vram_gb\"]}')"

    if errorlevel 1 (
        echo [ERROR] Failed to switch model
        echo [INFO] Check that model name is correct and registered
    ) else (
        echo.
        echo [OK] Per-model indices: Old indices preserved
        echo [INFO] Switching back will be instant ^(no re-indexing^)
        echo.
        echo Next steps:
        echo   - Index project: Project Management ^> Index New Project
        echo   - Or re-index: Project Management ^> Re-index Existing
        echo.
    )
) else (
    echo [ERROR] Invalid choice
)
echo.
pause
goto menu_restart

:configure_entity_tracking
echo.
echo === Configure Entity Tracking ===
echo.
echo Entity Tracking extracts additional code relationships during indexing:
echo   - Enum members
echo   - Default parameter values
echo   - Context manager usage
echo.
echo Impact:
echo   - Enabled: More detailed relationship data ^(~25%% slower indexing^)
echo   - Disabled: Core relationships only ^(faster indexing^)
echo.
echo Core relationships ^(always tracked^):
echo   - Inheritance, type annotations, imports
echo   - Decorators, exceptions, instantiations
echo   - Class attributes, dataclass fields, constants
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Entity Tracking:', 'Enabled' if cfg.performance.enable_entity_tracking else 'Disabled')" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable Entity Tracking
echo   2. Disable Entity Tracking
echo   0. Back to Entity Tracking Configuration
echo.
set "entity_choice="
set /p entity_choice="Select option (0-2): "

if not defined entity_choice goto entity_tracking_menu
if "!entity_choice!"=="" goto entity_tracking_menu
if "!entity_choice!"=="0" goto entity_tracking_menu

if "!entity_choice!"=="1" (
    echo.
    echo [INFO] Enabling entity tracking...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_entity_tracking = True; mgr.save_config(cfg); print('[OK] Entity tracking enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!entity_choice!"=="2" (
    echo.
    echo [INFO] Disabling entity tracking...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.performance.enable_entity_tracking = False; mgr.save_config(cfg); print('[OK] Entity tracking disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        REM Notify running MCP server to reload config
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)

if not "!entity_choice!"=="1" if not "!entity_choice!"=="2" (
    echo [ERROR] Invalid choice. Please select 0-2.
)
pause
goto entity_tracking_menu

:configure_context_enhancement
echo.
echo === Configure Context Enhancement ===
echo.
echo Context Enhancement includes import statements and class signatures in embeddings.
echo This improves retrieval quality by 1-5%% for method and class searches.
echo.
echo Features:
echo   - Import Context: Include import statements from file header
echo   - Class Context: Include parent class signature for methods
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Import Context:', 'Enabled' if cfg.embedding.enable_import_context else 'Disabled'); print('  Class Context:', 'Enabled' if cfg.embedding.enable_class_context else 'Disabled'); print('  Max Import Lines:', cfg.embedding.max_import_lines); print('  Max Class Signature Lines:', cfg.embedding.max_class_signature_lines)" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   1. Enable Import Context
echo   2. Disable Import Context
echo   3. Enable Class Context
echo   4. Disable Class Context
echo   5. Set Max Import Lines
echo   6. Set Max Class Signature Lines
echo   0. Back to Entity Tracking Configuration
echo.
set "ctx_choice="
set /p ctx_choice="Select option (0-6): "

if not defined ctx_choice goto entity_tracking_menu
if "!ctx_choice!"=="" goto entity_tracking_menu
if "!ctx_choice!"=="0" goto entity_tracking_menu

if "!ctx_choice!"=="1" (
    echo.
    echo [INFO] Enabling import context...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_import_context = True; mgr.save_config(cfg); print('[OK] Import context enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!ctx_choice!"=="2" (
    echo.
    echo [INFO] Disabling import context...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_import_context = False; mgr.save_config(cfg); print('[OK] Import context disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!ctx_choice!"=="3" (
    echo.
    echo [INFO] Enabling class context...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_class_context = True; mgr.save_config(cfg); print('[OK] Class context enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!ctx_choice!"=="4" (
    echo.
    echo [INFO] Disabling class context...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.enable_class_context = False; mgr.save_config(cfg); print('[OK] Class context disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
)
if "!ctx_choice!"=="5" (
    echo.
    set "max_lines="
    set /p max_lines="Enter max import lines (1-50, current default: 10): "
    if defined max_lines (
        echo [INFO] Setting max import lines to: !max_lines!
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.max_import_lines = int('!max_lines!'); mgr.save_config(cfg); print('[OK] Max import lines updated to !max_lines!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number.
        ) else (
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
)
if "!ctx_choice!"=="6" (
    echo.
    set "max_sig_lines="
    set /p max_sig_lines="Enter max class signature lines (1-20, current default: 5): "
    if defined max_sig_lines (
        echo [INFO] Setting max class signature lines to: !max_sig_lines!
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.embedding.max_class_signature_lines = int('!max_sig_lines!'); mgr.save_config(cfg); print('[OK] Max class signature lines updated to !max_sig_lines!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number.
        ) else (
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
)

if not "!ctx_choice!"=="1" if not "!ctx_choice!"=="2" if not "!ctx_choice!"=="3" if not "!ctx_choice!"=="4" if not "!ctx_choice!"=="5" if not "!ctx_choice!"=="6" (
    echo [ERROR] Invalid choice. Please select 0-6.
)
pause
goto entity_tracking_menu

:configure_chunking
echo.
echo === Configure Chunking Settings ===
echo.
echo Chunking settings control how code is split into semantic units.
echo.
echo Current Settings:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Large Node Splitting:', 'Enabled' if cfg.chunking.enable_large_node_splitting else 'Disabled'); print('  Max Chunk Lines:', cfg.chunking.max_chunk_lines); print('  Split Size Method:', cfg.chunking.split_size_method); print('  Max Split Chars:', cfg.chunking.max_split_chars); print('  Sizing Mode:', cfg.chunking.sizing_mode); print('  Adaptive Max Multiplier:', cfg.chunking.adaptive_multiplier_max); print('  Adaptive Min Multiplier:', cfg.chunking.adaptive_multiplier_min); print('  Max Complexity Cap:', cfg.chunking.max_complexity_cap)" 2>nul
if errorlevel 1 (
    echo   [WARN] Could not read configuration - run option 9 ^(Reset to Defaults^) from Search Configuration menu
)
echo.
echo   --- Large Node Splitting ---
echo   1. Enable Large Node Splitting          - Split functions ^> threshold at AST boundaries
echo   2. Disable Large Node Splitting         - Keep large functions intact
echo   3. Set Split Size Method                - lines or characters (default: characters)
echo   4. Set Max Chunk Lines                  - Line threshold (default: 100)
echo   5. Set Max Split Characters             - Character threshold (1000-10000, default: 1600)
echo.
echo   --- Adaptive Sizing ---
echo   6. Set Sizing Mode                      - fixed (static) or adaptive (repo-profiled P75 + complexity)
echo   7. Set Adaptive Max Multiplier          - T_max: P75 x this for low-complexity (1.0-2.0, default: 1.3)
echo   8. Set Adaptive Min Multiplier          - T_min: P75 x this for high-complexity (0.1-1.0, default: 0.5)
echo   9. Set Max Complexity Cap               - CC ceiling for normalization (5-100, default: 30)
echo.
echo   0. Back to Search Configuration
echo.
set "chunk_choice="
set /p chunk_choice="Select option (0-9): "

if not defined chunk_choice goto search_config_menu
if "!chunk_choice!"=="" goto search_config_menu
if "!chunk_choice!"=="0" goto search_config_menu

REM --- Large Node Splitting Handlers ---
if "!chunk_choice!"=="1" (
    echo.
    echo [INFO] Enabling large node splitting...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.enable_large_node_splitting = True; mgr.save_config(cfg); print('[OK] Large node splitting enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Functions exceeding threshold will be split at AST boundaries
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="2" (
    echo.
    echo [INFO] Disabling large node splitting...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.enable_large_node_splitting = False; mgr.save_config(cfg); print('[OK] Large node splitting disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Large functions will remain intact
        echo [INFO] Re-index project to apply changes
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="3" (
    echo.
    echo Select split size method:
    echo   1. characters - Character-based splitting ^(recommended, +54%% Recall^)
    echo   2. lines      - Line-based splitting
    echo.
    set "split_method_choice="
    set /p split_method_choice="Enter choice (1-2): "
    if "!split_method_choice!"=="1" (
        echo [INFO] Setting split size method to characters...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.split_size_method = 'characters'; mgr.save_config(cfg); print('[OK] Split size method set to characters')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            echo [INFO] Functions will be split at character boundaries
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    if "!split_method_choice!"=="2" (
        echo [INFO] Setting split size method to lines...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.split_size_method = 'lines'; mgr.save_config(cfg); print('[OK] Split size method set to lines')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            echo [INFO] Functions will be split at line boundaries
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="4" (
    echo.
    set "max_lines="
    set /p max_lines="Enter max chunk lines (10-500, default: 100): "
    if defined max_lines (
        echo [INFO] Setting max chunk lines to: !max_lines!
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.max_chunk_lines = int('!max_lines!'); mgr.save_config(cfg); print('[OK] Max chunk lines updated to !max_lines!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number.
        ) else (
            echo [INFO] Functions exceeding !max_lines! lines will be split (if enabled and method=lines^)
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="5" (
    echo.
    set "max_chars="
    set /p max_chars="Enter max split characters (1000-10000, default: 1600): "
    if defined max_chars (
        echo [INFO] Setting max split characters to: !max_chars!
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, ChunkingConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = int('!max_chars!'); err = validate_field_value(ChunkingConfig, 'max_split_chars', val); assert err is None, err; cfg.chunking.max_split_chars = val; mgr.save_config(cfg); print('[OK] Max split characters updated to !max_chars!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration. Please enter a valid number between 1000 and 10000.
        ) else (
            echo [INFO] Functions exceeding !max_chars! characters will be split (if enabled and method=characters^)
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)

REM --- Adaptive Sizing Handlers ---
if "!chunk_choice!"=="6" (
    echo.
    echo Select sizing mode:
    echo   1. fixed    - Static thresholds ^(current: max_split_chars^)
    echo   2. adaptive - Repo-profiled P75 baseline + complexity modulation
    echo.
    set "sizing_mode_choice="
    set /p sizing_mode_choice="Enter choice (1-2): "
    if "!sizing_mode_choice!"=="1" (
        echo [INFO] Setting sizing mode to fixed...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.sizing_mode = 'fixed'; mgr.save_config(cfg); print('[OK] Sizing mode set to fixed')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            echo [INFO] Static chunk size thresholds will be used
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    if "!sizing_mode_choice!"=="2" (
        echo [INFO] Setting sizing mode to adaptive...
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.chunking.sizing_mode = 'adaptive'; mgr.save_config(cfg); print('[OK] Sizing mode set to adaptive')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Failed to save configuration
        ) else (
            echo [INFO] Repo profiling ^(P75 + complexity^) will be used for chunk sizing
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="7" (
    echo.
    echo Enter adaptive max multiplier (1.0-2.0, default: 1.3^):
    echo   Controls chunk size for LOW-complexity functions: T_max = P75_baseline x this
    echo.
    set "adapt_max="
    set /p adapt_max="Enter value: "
    if defined adapt_max if not "!adapt_max!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, ChunkingConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = float('!adapt_max!'); err = validate_field_value(ChunkingConfig, 'adaptive_multiplier_max', val); assert err is None, err; cfg.chunking.adaptive_multiplier_max = val; mgr.save_config(cfg); print('[OK] Adaptive max multiplier updated to !adapt_max!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 1.0 and 2.0
        ) else (
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="8" (
    echo.
    echo Enter adaptive min multiplier (0.1-1.0, default: 0.5^):
    echo   Controls chunk size for HIGH-complexity functions: T_min = P75_baseline x this
    echo.
    set "adapt_min="
    set /p adapt_min="Enter value: "
    if defined adapt_min if not "!adapt_min!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, ChunkingConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = float('!adapt_min!'); err = validate_field_value(ChunkingConfig, 'adaptive_multiplier_min', val); assert err is None, err; cfg.chunking.adaptive_multiplier_min = val; mgr.save_config(cfg); print('[OK] Adaptive min multiplier updated to !adapt_min!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 0.1 and 1.0
        ) else (
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)
if "!chunk_choice!"=="9" (
    echo.
    echo Enter max complexity cap (5-100, default: 30^):
    echo   Cyclomatic complexity ceiling for Cv normalization
    echo.
    set "max_cc="
    set /p max_cc="Enter value: "
    if defined max_cc if not "!max_cc!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager, validate_field_value, ChunkingConfig; mgr = get_config_manager(); cfg = mgr.load_config(); val = int('!max_cc!'); err = validate_field_value(ChunkingConfig, 'max_complexity_cap', val); assert err is None, err; cfg.chunking.max_complexity_cap = val; mgr.save_config(cfg); print('[OK] Max complexity cap updated to !max_cc!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 5 and 100
        ) else (
            echo [INFO] Re-index project to apply changes
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto chunking_menu_end
)

if not "!chunk_choice!"=="1" if not "!chunk_choice!"=="2" if not "!chunk_choice!"=="3" if not "!chunk_choice!"=="4" if not "!chunk_choice!"=="5" if not "!chunk_choice!"=="6" if not "!chunk_choice!"=="7" if not "!chunk_choice!"=="8" if not "!chunk_choice!"=="9" (
    echo [ERROR] Invalid choice. Please select 0-9.
)
:chunking_menu_end
pause
goto search_config_menu

:output_ranking_menu
echo.
echo === Output ^& Ranking Enhancements ===
echo.
echo Controls post-retrieval result ordering and scoring adjustments.
echo Changes apply immediately (no re-indexing required).
echo.
echo Current Settings:
if exist ".venv\Scripts\python.exe" (
    ".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); g = cfg.graph_enhanced; o = cfg.output; print('  Source-Position Ordering:', 'Enabled' if o.source_order_output else 'Disabled'); print('  Centrality BM25 Boost:', 'Enabled' if g.centrality_bm25_boost else 'Disabled'); print('  Centrality Boost Threshold:', g.centrality_boost_threshold); print('  Centrality Boost Factor:', g.centrality_boost_factor); print('  Centrality Boost Cap:', g.centrality_boost_cap)" 2>nul
) else (
    echo   Python environment not available - showing defaults
    echo   Source-Position Ordering: Enabled
    echo   Centrality BM25 Boost: Enabled
)
echo.
echo   --- Source-Position Ordering (DOS RAG, +5.3%% LLM accuracy) ---
echo   1. Enable Source-Position Ordering  - Group results by file, sort by line number
echo   2. Disable Source-Position Ordering - Keep results sorted by relevance score
echo.
echo   --- Centrality-Adaptive BM25 Boost (LIMIT paper, DeepMind ICLR 2026) ---
echo   3. Enable Centrality BM25 Boost     - Boost high-centrality chunks (base classes, utilities)
echo   4. Disable Centrality BM25 Boost    - Use raw blended scores only
echo   5. Set Boost Threshold              - Centrality score to trigger boost (default: 0.02)
echo   6. Set Boost Factor                 - Multiplier: boost = centrality x factor (default: 5.0)
echo   7. Set Boost Cap                    - Maximum boost added to score (default: 0.15)
echo.
echo   0. Back to Search Configuration
echo.
set "rank_choice="
set /p rank_choice="Select option (0-7): "

if not defined rank_choice goto search_config_menu
if "!rank_choice!"=="" goto search_config_menu
if "!rank_choice!"=="0" goto search_config_menu

if "!rank_choice!"=="1" (
    echo.
    echo [INFO] Enabling source-position ordering...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.output.source_order_output = True; mgr.save_config(cfg); print('[OK] Source-position ordering enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Results from the same file will be grouped and sorted by line number
        echo [INFO] Gap indicators show omitted lines between non-contiguous chunks
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="2" (
    echo.
    echo [INFO] Disabling source-position ordering...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.output.source_order_output = False; mgr.save_config(cfg); print('[OK] Source-position ordering disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Results will be returned in relevance-score order
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="3" (
    echo.
    echo [INFO] Enabling centrality BM25 boost...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.graph_enhanced.centrality_bm25_boost = True; mgr.save_config(cfg); print('[OK] Centrality BM25 boost enabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] High-centrality chunks (base classes, utilities) will receive score boost
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="4" (
    echo.
    echo [INFO] Disabling centrality BM25 boost...
    ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); cfg.graph_enhanced.centrality_bm25_boost = False; mgr.save_config(cfg); print('[OK] Centrality BM25 boost disabled')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] Blended scores will be used without centrality adjustment
        ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="5" (
    echo.
    set "boost_thresh="
    set /p boost_thresh="Enter centrality boost threshold (0.001-0.5, default: 0.02): "
    if defined boost_thresh if not "!boost_thresh!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); val = float('!boost_thresh!'); assert 0.001 <= val <= 0.5, 'Out of range'; cfg.graph_enhanced.centrality_boost_threshold = val; mgr.save_config(cfg); print('[OK] Centrality boost threshold updated to !boost_thresh!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 0.001 and 0.5
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="6" (
    echo.
    set "boost_factor="
    set /p boost_factor="Enter boost factor (1.0-20.0, default: 5.0): "
    if defined boost_factor if not "!boost_factor!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); val = float('!boost_factor!'); assert 1.0 <= val <= 20.0, 'Out of range'; cfg.graph_enhanced.centrality_boost_factor = val; mgr.save_config(cfg); print('[OK] Centrality boost factor updated to !boost_factor!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 1.0 and 20.0
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto output_ranking_menu_end
)
if "!rank_choice!"=="7" (
    echo.
    set "boost_cap="
    set /p boost_cap="Enter boost cap (0.01-0.5, default: 0.15): "
    if defined boost_cap if not "!boost_cap!"=="" (
        ".\.venv\Scripts\python.exe" -c "from search.config import get_config_manager; mgr = get_config_manager(); cfg = mgr.load_config(); val = float('!boost_cap!'); assert 0.01 <= val <= 0.5, 'Out of range'; cfg.graph_enhanced.centrality_boost_cap = val; mgr.save_config(cfg); print('[OK] Centrality boost cap updated to !boost_cap!')" 2>nul
        if errorlevel 1 (
            echo [ERROR] Invalid value. Must be between 0.01 and 0.5
        ) else (
            ".\.venv\Scripts\python.exe" tools\notify_server.py reload_config >nul 2>&1
        )
    )
    goto output_ranking_menu_end
)

echo [ERROR] Invalid choice. Please select 0-7.
:output_ranking_menu_end
pause
goto output_ranking_menu

:configure_output_format
echo.
echo === Configure Output Format ===
echo.
echo Output formatting controls token usage in MCP tool responses.
echo All formats preserve 100%% of data, only changing encoding.
echo.
echo Available Formats:
echo   verbose - Verbose (indent=2, all fields)        0%% reduction
echo   compact - Omit empty fields, no indent       30-40%% reduction
echo   ultra   - Tabular arrays with headers        45-55%% reduction (default)
echo.
echo Token Reduction Examples (find_connections with 5 callers):
echo   Verbose: 3,259 chars (~814 tokens)
echo   Compact: 2,167 chars (~541 tokens) - 33.5%% smaller
echo   Ultra:   1,877 chars (~469 tokens) - 42.4%% smaller
echo.
echo Current Setting:
".\.venv\Scripts\python.exe" -c "from search.config import get_search_config; cfg = get_search_config(); print('  Output Format:', cfg.output.format)" 2>nul
echo.
echo   1. Verbose (Full Output, Backward Compatible)
echo   2. Compact (Recommended Default)
echo   3. Ultra (Maximum Compression)
echo   0. Back to Main Menu
echo.
set "format_choice="
set /p format_choice="Select option (0-3): "

if not defined format_choice goto menu_restart
if "!format_choice!"=="" goto menu_restart
if "!format_choice!"=="0" goto menu_restart

if "!format_choice!"=="1" (
    echo.
    echo [INFO] Setting output format to: verbose
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.output.format = 'verbose'; mgr.save_config(cfg); print('[OK] Output format set to verbose')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] All MCP tool responses will use verbose format (full output^)
    )
)
if "!format_choice!"=="2" (
    echo.
    echo [INFO] Setting output format to: compact
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.output.format = 'compact'; mgr.save_config(cfg); print('[OK] Output format set to compact')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] All MCP tool responses will omit empty fields (30-40%% reduction^)
    )
)
if "!format_choice!"=="3" (
    echo.
    echo [INFO] Setting output format to: ultra
    ".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager; mgr = SearchConfigManager(); cfg = mgr.load_config(); cfg.output.format = 'ultra'; mgr.save_config(cfg); print('[OK] Output format set to ultra')" 2>nul
    if errorlevel 1 (
        echo [ERROR] Failed to save configuration
    ) else (
        echo [INFO] All MCP tool responses will use tabular arrays (45-55%% reduction^)
        echo [WARNING] Verify agent understanding with test queries
    )
)

if not "!format_choice!"=="1" if not "!format_choice!"=="2" if not "!format_choice!"=="3" (
    echo [ERROR] Invalid choice. Please select 0-3.
)
pause
goto menu_restart

:release_resources
echo.
echo === Release Resources ===
echo.
echo This will free GPU memory and cached resources:
echo   - Close metadata DB connections
echo   - Shutdown neural reranker
echo   - Clear cached embedders
echo   - Clear GPU cache (CUDA)
echo.

REM Check if SSE server is running on port 8765
netstat -an 2>nul | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 (
    echo [WARNING] MCP SSE Server is not running on port 8765
    echo [INFO] Start the server first with option 1 ^(Quick Start Server^)
    echo.
    pause
    goto menu_restart
)

echo [INFO] Releasing resources via MCP server...
echo.
powershell -Command "try { $response = Invoke-WebRequest -Uri 'http://localhost:8765/cleanup' -Method POST -TimeoutSec 30 -UseBasicParsing; $content = $response.Content | ConvertFrom-Json; if ($content.success) { Write-Host '[OK]' $content.message } else { Write-Host '[ERROR]' $content.error } } catch { Write-Host '[ERROR] Failed to connect to MCP server:' $_.Exception.Message }"
echo.
goto menu_restart

:reset_config
echo.
echo [INFO] Resetting to default configuration ^(embedding/reranker models preserved^)...
echo.
REM Reset every field to the SearchConfig() default except embedding.model_name /
REM reranker.model_name, which select the on-disk index directory (project_id) and
REM must never be silently repointed by a reset. Print the resulting values instead
REM of a hand-typed echo block so the echo can never disagree with what was written.
".\.venv\Scripts\python.exe" -c "from search.config import SearchConfigManager, SearchConfig; mgr = SearchConfigManager(); old = mgr.load_config(); cfg = SearchConfig(); cfg.embedding.model_name = old.embedding.model_name; cfg.reranker.model_name = old.reranker.model_name; mgr.save_config(cfg); print('[OK] Configuration reset to defaults and saved'); print(); print('  Search Mode:'); print('    - Mode:', cfg.search_mode.default_mode); print('    - BM25 Weight:', cfg.search_mode.bm25_weight); print('    - Dense Weight:', cfg.search_mode.dense_weight); print('    - Parallel Search:', 'Enabled' if cfg.performance.use_parallel_search else 'Disabled'); print(); print('  Embedding Model:', cfg.embedding.model_name); print(); print('  Neural Reranker:'); print('    - Enabled:', cfg.reranker.enabled); print('    - Model:', cfg.reranker.model_name); print('    - Top-K Candidates:', cfg.reranker.top_k_candidates); print(); print('  Entity Tracking:'); print('    - Entity Tracking:', 'Enabled' if cfg.performance.enable_entity_tracking else 'Disabled'); print('    - Import Context:', 'Enabled' if cfg.embedding.enable_import_context else 'Disabled'); print('    - Class Context:', 'Enabled' if cfg.embedding.enable_class_context else 'Disabled'); print(); print('  Chunking Settings:'); print('    - Large Node Splitting:', 'Enabled' if cfg.chunking.enable_large_node_splitting else 'Disabled'); print('    - Max Chunk Lines:', cfg.chunking.max_chunk_lines); print('    - Split Size Method:', cfg.chunking.split_size_method); print('    - Max Split Chars:', cfg.chunking.max_split_chars); print('    - Sizing Mode:', cfg.chunking.sizing_mode); print('    - Adaptive Max Multiplier:', cfg.chunking.adaptive_multiplier_max); print('    - Adaptive Min Multiplier:', cfg.chunking.adaptive_multiplier_min); print('    - Max Complexity Cap:', cfg.chunking.max_complexity_cap); print(); print('  Output Format:', cfg.output.format)" 2>nul
if errorlevel 1 (
    echo [ERROR] Failed to reset config file
    set "CLAUDE_SEARCH_MODE=hybrid"
    set "CLAUDE_BM25_WEIGHT=0.35"
    set "CLAUDE_DENSE_WEIGHT=0.65"
    set "CLAUDE_ENABLE_HYBRID=true"
    echo [INFO] Reset environment variables for this session only
)
pause
goto search_config_menu


:menu_restart
echo.
echo Press any key to return to main menu...
pause >nul
cls
goto start

:exit_cleanly
echo.
echo [INFO] Exiting Claude Context MCP Server Launcher...
endlocal
exit /b 0

REM System Status Functions
:show_system_status
echo [Runtime Status]
if exist ".venv\Scripts\python.exe" (
    ".\.venv\Scripts\python.exe" scripts\get_system_status_fast.py 2>nul
) else (
    echo Runtime: Python | Status: Not installed
)
echo.
goto :eof

:show_detailed_status
echo System Configuration:
if exist ".venv\Scripts\python.exe" (
    ".\.venv\Scripts\python.exe" -c "import sys; print(f'  Python: {sys.version.split()[0]}')" 2>nul
    ".\.venv\Scripts\python.exe" -c "import torch; print(f'  PyTorch: {torch.__version__}'); print(f'  CUDA Available: {torch.cuda.is_available()}')" 2>nul
    ".\.venv\Scripts\python.exe" -c "import torch; [print(f'  GPU Count: {torch.cuda.device_count()}') or [print(f'    GPU {i}: {torch.cuda.get_device_name(i)}') for i in range(torch.cuda.device_count())] if torch.cuda.is_available() else print('  Note: Running in CPU-only mode')]" 2>nul
    ".\.venv\Scripts\python.exe" -c "import psutil; print(f'  System RAM: {psutil.virtual_memory().total // (1024**3)} GB'); print(f'  Available RAM: {psutil.virtual_memory().available // (1024**3)} GB')" 2>nul
    ".\.venv\Scripts\python.exe" -c "import importlib.util; print('  Hybrid Search: BM25 + Semantic [OK]' if all(importlib.util.find_spec(m) for m in ('rank_bm25','nltk')) else '  Hybrid Search: Not available [X]')" 2>nul
) else (
    echo   Python: Not installed
    echo   Status: Run install-windows.cmd first
)
goto :eof

:show_help
echo.
echo Claude Context MCP Server - Help ^& Documentation
echo ================================================
echo.
echo This server enables hybrid semantic code search in Claude Code.
echo.
echo Key Features:
echo   - 20 MCP Tools: Index, search, configure, manage projects
echo   - Low-Level MCP SDK: Official Anthropic implementation
echo   - Single-Model: selectable from 5 models ^(BGE-M3, F2LLM-v2-330M, EmbeddingGemma, Qwen3-0.6B, F2LLM-v2-0.6B^)
echo   - Neural Reranking: Cross-encoder model ^(15-25%% quality boost^)
echo   - Hybrid Search: BM25 + Semantic for optimal accuracy
echo   - 85-95%% Token Reduction: Validated benchmark results
echo   - Multi-language Support: 9 languages, 27 extensions
echo   - Local Processing: No API calls, complete privacy
echo.
echo Quick Start:
echo   1. Run: install-windows.cmd ^(first time setup^)
echo   2. Verify: verify-installation.cmd ^(test installation^)
echo   3. Configure: scripts\batch\manual_configure.bat
echo   4. In Claude Code: Run /mcp-search to load the skill
echo   5. Ask Claude naturally: "index my project" or "search for X"
echo.
echo Interactive Menu Usage:
echo   start_mcp_server.cmd          - Launch interactive menu
echo   start_mcp_server.cmd --help   - Show this help
echo   start_mcp_server.cmd --debug  - Start with debug logging
echo.
echo Documentation:
echo   Root Directory:
echo     - README.md: Complete setup guide and quick start
echo.
echo   docs/ Directory:
echo     - DOCUMENTATION_INDEX.md: Master reference guide
echo     - ADVANCED_FEATURES_GUIDE.md: Multi-hop, graph search
echo     - VERSION_HISTORY.md: Complete feature timeline
echo     - INSTALLATION_GUIDE.md: Detailed installation steps
echo     - BENCHMARKS.md: Performance metrics and validation
echo     - HYBRID_SEARCH_CONFIGURATION_GUIDE.md: Search tuning
echo     - MODEL_MIGRATION_GUIDE.md: Model switching guide
echo     - MCP_TOOLS_REFERENCE.md: MCP tools documentation
echo     - TESTING_GUIDE.md: Test suite documentation
echo     - GIT_WORKFLOW.md: Git automation scripts
echo.
echo The MCP server runs on http://localhost:8765/mcp by default.
echo Use menu option 1 to start the HTTP server for Claude Code.
echo.
pause
goto menu_restart

REM ============================================================================
REM Reusable Subroutines
REM ============================================================================

:select_indexed_project
REM Reusable project selection logic with grouped display
REM Usage: call :select_indexed_project "action description" ["<option words>"]
REM   scip     = show each project's SCIP table state (up to date / stale / none)
REM   index    = show each project's search-index state (slower: loads the index check)
REM   multi    = accept several numbers, comma- or space-separated (else exactly one)
REM   rustscip = also show SCIP state, and add call_graph.rust_scip (on/off) per project
REM Sets: SELECTED_PROJECT_PATH, SELECTED_PROJECT_NAME, SELECTED_PROJECT_MODELS (first
REM       project), SELECTED_COUNT, and SELECTED_LIST = a file with one
REM       name^|path^|models[^|on/off] line per project, in typed order
REM Returns: errorlevel 0 on success, 1 on cancel or invalid input

set "ACTION_DESC=%~1"
REM Underscores keep the variable defined when no 2nd argument is given.
set "SELECT_OPTS=_%~2_"
set "SELECT_MULTI="
if /i not "%SELECT_OPTS%"=="%SELECT_OPTS:multi=%" set "SELECT_MULTI=1"
set "RESOLVE_ARGS=--single"
if defined SELECT_MULTI set "RESOLVE_ARGS="
if /i not "%SELECT_OPTS%"=="%SELECT_OPTS:rustscip=%" set "RESOLVE_ARGS=%RESOLVE_ARGS% --rust-scip"
set "SELECTED_LIST=%TEMP%\mcp_selected_projects.txt"
set "SELECT_ARGS="
if /i not "%SELECT_OPTS%"=="%SELECT_OPTS:scip=%" set "SELECT_ARGS=%SELECT_ARGS% --scip"
if /i not "%SELECT_OPTS%"=="%SELECT_OPTS:index=%" set "SELECT_ARGS=%SELECT_ARGS% --freshness"
if /i not "%SELECT_OPTS%"=="%SELECT_OPTS:index=%" echo [INFO] Checking index freshness...
REM --colour: ANSI colour on the state words (STALE red, CURRENT blue); echo shows it.
if defined SELECT_ARGS set "SELECT_ARGS=%SELECT_ARGS% --colour"

REM Get grouped project list (fields: index|name|path|models|scip|index_status, "-" = none)
REM index_status: the text after "Index" per model row, rows separated by ";;"
set "TEMP_PROJECTS=%TEMP%\mcp_projects_select_grouped.txt"
call ".\.venv\Scripts\python.exe" scripts\list_projects_parseable.py %SELECT_ARGS% > "%TEMP_PROJECTS%" 2>nul

REM Check if any projects exist
findstr /R "." "%TEMP_PROJECTS%" >nul 2>&1
if errorlevel 1 (
    echo [INFO] No indexed projects found.
    echo [INFO] Index a project first via: Project Management ^> Index New Project
    del "%TEMP_PROJECTS%" 2>nul
    pause
    exit /b 1
)

REM Display grouped projects
echo Select project to %ACTION_DESC%:
echo.
for /f "tokens=1-6 delims=|" %%a in (%TEMP_PROJECTS%) do (
    echo   %%a. %%b
    echo      Path: %%c
    echo      Models: %%d
    if not "%%e"=="-" if not "%%e"=="" echo      SCIP: %%e
    if not "%%f"=="-" if not "%%f"=="" (
        set "INDEX_FIELD=%%f"
        for %%m in ("!INDEX_FIELD:;;=" "!") do echo      Index%%~m
    )
    echo.
)
echo   0. Cancel
echo.
set "project_choice="
if defined SELECT_MULTI (
    echo Several projects run one after another, in the order you type them.
    set /p project_choice="Select project number(s), comma- or space-separated (0 to cancel): "
) else (
    set /p project_choice="Select project number (0 to cancel): "
)

REM Resolve the answer against the same list the user saw.
REM Exit 0 = rows written, 1 = invalid ([ERROR] on screen), 2 = cancel.
call ".\.venv\Scripts\python.exe" scripts\resolve_project_selection.py --list "%TEMP_PROJECTS%" --choice "!project_choice!" %RESOLVE_ARGS% > "%SELECTED_LIST%"
set "resolve_rc=!ERRORLEVEL!"
del "%TEMP_PROJECTS%" 2>nul
if "!resolve_rc!"=="2" (
    del "%SELECTED_LIST%" 2>nul
    exit /b 1
)
if not "!resolve_rc!"=="0" (
    del "%SELECTED_LIST%" 2>nul
    pause
    exit /b 1
)

REM First project into SELECTED_PROJECT_*, count all of them
set "SELECTED_PROJECT_NAME="
set "SELECTED_PROJECT_PATH="
set "SELECTED_PROJECT_MODELS="
set "SELECTED_COUNT=0"
for /f "usebackq tokens=1-3 delims=|" %%a in ("%SELECTED_LIST%") do (
    set /a SELECTED_COUNT+=1
    if "!SELECTED_COUNT!"=="1" (
        set "SELECTED_PROJECT_NAME=%%a"
        set "SELECTED_PROJECT_PATH=%%b"
        set "SELECTED_PROJECT_MODELS=%%c"
    )
)

REM Validate selection
if not defined SELECTED_PROJECT_PATH (
    echo [ERROR] Invalid selection
    del "%SELECTED_LIST%" 2>nul
    pause
    exit /b 1
)

exit /b 0

:run_project_chain
REM Runs one action on every project in %SELECTED_LIST%, one after another.
REM Usage: call :run_project_chain incremental ^| force ^| scip ^| scip_full
REM   scip_full = SCIP index, then a full index pass (only when rust_scip is on).
REM A failed project does not stop the chain; a summary follows the last one.
set "CHAIN_KIND=%~1"
set "CHAIN_I=0"
set "CHAIN_OK=0"
set "CHAIN_FAILED=0"
set "CHAIN_SKIPPED=0"
set "CHAIN_FAILED_NAMES="
set "CHAIN_SCIP_ONLY_NAMES="
for /f "usebackq tokens=1-4 delims=|" %%a in ("%SELECTED_LIST%") do (
    call :run_chain_step "%%a" "%%b" "%%d"
)
del "%SELECTED_LIST%" 2>nul
echo.
echo ======================================================================
echo [SUMMARY] !CHAIN_OK! ok, !CHAIN_FAILED! failed, !CHAIN_SKIPPED! skipped ^(of !SELECTED_COUNT!^)
if defined CHAIN_FAILED_NAMES echo [SUMMARY] Failed:!CHAIN_FAILED_NAMES!
if defined CHAIN_SCIP_ONLY_NAMES echo [SUMMARY] SCIP ok, full pass skipped ^(rust_scip off^):!CHAIN_SCIP_ONLY_NAMES!
echo ======================================================================
exit /b 0

:run_chain_step
REM One project of :run_project_chain. Args: "name" "path" "rust_scip on/off"
set "STEP_NAME=%~1"
set "STEP_PATH=%~2"
set "STEP_RUST_SCIP=%~3"
set /a CHAIN_I+=1
echo.
echo ======================================================================
echo [!CHAIN_I!/!SELECTED_COUNT!] !STEP_NAME! - !STEP_PATH!
echo ======================================================================
if /i "%CHAIN_KIND%"=="scip" goto chain_step_scip
if /i "%CHAIN_KIND%"=="scip_full" goto chain_step_scip
call :release_server_resources
echo [INFO] Loading Python modules...
".\.venv\Scripts\python.exe" tools\batch_index.py --path "!STEP_PATH!" --mode %CHAIN_KIND%
if errorlevel 1 goto chain_step_failed
goto chain_step_ok

:chain_step_scip
if not exist "!STEP_PATH!\Cargo.toml" (
    echo [WARN] No Cargo.toml in this project - SCIP needs a Cargo workspace root. Skipped.
    set /a CHAIN_SKIPPED+=1
    exit /b 0
)
call :release_server_resources
".\.venv\Scripts\python.exe" tools\scip_index.py --path "!STEP_PATH!"
REM Exit 3: the SCIP table is current and the index has read it - nothing to do.
REM errorlevel N means N or more, so test 4+ (a real failure) and 3 before 1.
if errorlevel 4 goto chain_step_failed
if errorlevel 3 (
    set /a CHAIN_SKIPPED+=1
    exit /b 0
)
if errorlevel 1 goto chain_step_failed
if /i not "%CHAIN_KIND%"=="scip_full" goto chain_step_ok
if /i not "!STEP_RUST_SCIP!"=="on" (
    echo [WARN] call_graph.rust_scip is off for this project: SCIP index made, full index pass skipped.
    set "CHAIN_SCIP_ONLY_NAMES=!CHAIN_SCIP_ONLY_NAMES! !STEP_NAME!"
    goto chain_step_ok
)
echo.
echo [INFO] Full index pass, so the call graph reads the new SCIP table...
call :release_server_resources
".\.venv\Scripts\python.exe" tools\batch_index.py --path "!STEP_PATH!" --mode force
if errorlevel 1 goto chain_step_failed
goto chain_step_ok

:chain_step_ok
set /a CHAIN_OK+=1
exit /b 0

:chain_step_failed
echo [ERROR] !STEP_NAME! failed with exit code !ERRORLEVEL!.
set /a CHAIN_FAILED+=1
set "CHAIN_FAILED_NAMES=!CHAIN_FAILED_NAMES! !STEP_NAME!"
exit /b 0

:release_server_resources
REM Ask a running MCP server (port 8765) to release GPU memory and caches.
netstat -an 2>nul | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if errorlevel 1 exit /b 0
echo [INFO] MCP Server detected on port 8765 - releasing resources first...
powershell -Command "try { $r = Invoke-WebRequest -Uri 'http://localhost:8765/cleanup' -Method POST -TimeoutSec 10 -UseBasicParsing; Write-Host '[OK] Server resources released' } catch { Write-Host '[WARNING] Could not release server resources:' $_.Exception.Message }"
echo.
exit /b 0
