// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {FlapAIConsumerBase, IFlapAIProvider} from "./IFlapAIProvider.sol";

/// @title HeiXiaZiOracle
/// @notice AI Task Engine powered by Butterfly Oracle.
///         - Task generation: Oracle picks from candidate tasks
///         - Judging: Oracle picks winner from submissions
///         - All decisions are on-chain verifiable via Oracle reasoning CID
contract HeiXiaZiOracle is FlapAIConsumerBase {

    uint256 public constant MODEL_ID = 0; // Gemini 3 Flash — 0.005 BNB

    address public owner;
    address public treasury;

    // ── Request Types ──
    enum ReqType { NONE, GENERATE_TASK, JUDGE }

    struct OracleRequest {
        ReqType reqType;
        uint256 taskRound;
        uint8 numChoices;
        uint64 timestamp;
    }

    // ── Task State ──
    uint256 public currentRound;
    uint256 public totalPaidBnb;
    uint256 public totalWinners;

    struct Task {
        uint256 round;
        uint8 selectedIndex;       // Oracle's choice for task
        uint256 prizeBnb;
        uint64 createdAt;
        uint64 judgedAt;
        address winner;
        uint8 winnerIndex;         // Oracle's choice for winner
        bool paid;
        uint256 generateReqId;
        uint256 judgeReqId;
    }

    mapping(uint256 => Task) public tasks;             // round => Task
    mapping(uint256 => OracleRequest) public requests;  // reqId => OracleRequest
    mapping(uint256 => address[]) public submissions;   // round => submitter addresses

    uint256 private _lastReqId;

    // ── Events ──
    event TaskGenerateRequested(uint256 indexed round, uint256 requestId, uint8 numChoices);
    event TaskGenerated(uint256 indexed round, uint8 selectedIndex, uint256 requestId);
    event JudgeRequested(uint256 indexed round, uint256 requestId, uint8 numSubmissions);
    event WinnerJudged(uint256 indexed round, address indexed winner, uint8 winnerIndex, uint256 requestId);
    event PrizePaid(uint256 indexed round, address indexed winner, uint256 amount);

    error NotOwner();
    error RequestPending();
    error NoSubmissions();
    error RoundNotActive();
    error AlreadySubmitted();

    modifier auth() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(address _treasury) {
        owner = msg.sender;
        treasury = _treasury;
    }

    // ── FlapAIConsumerBase overrides ──
    function lastRequestId() public view override returns (uint256) { return _lastReqId; }

    function _fulfillReasoning(uint256 reqId, uint8 choice) internal override {
        OracleRequest storage req = requests[reqId];

        if (req.reqType == ReqType.GENERATE_TASK) {
            Task storage t = tasks[req.taskRound];
            t.selectedIndex = choice;
            t.createdAt = uint64(block.timestamp);
            emit TaskGenerated(req.taskRound, choice, reqId);

        } else if (req.reqType == ReqType.JUDGE) {
            Task storage t = tasks[req.taskRound];
            address[] storage subs = submissions[req.taskRound];

            uint256 idx = uint256(choice);
            if (idx >= subs.length) idx = 0;

            address winner = subs[idx];
            t.winner = winner;
            t.winnerIndex = uint8(idx);
            t.judgedAt = uint64(block.timestamp);
            t.judgeReqId = reqId;

            // Auto-pay prize
            if (t.prizeBnb > 0 && address(this).balance >= t.prizeBnb) {
                (bool ok,) = payable(winner).call{value: t.prizeBnb}("");
                t.paid = ok;
                if (ok) {
                    totalPaidBnb += t.prizeBnb;
                    totalWinners++;
                    emit PrizePaid(req.taskRound, winner, t.prizeBnb);
                }
            }

            emit WinnerJudged(req.taskRound, winner, uint8(idx), reqId);
        }

        _lastReqId = 0;
    }

    function _onFlapAIRequestRefunded(uint256 reqId) internal override {
        _lastReqId = 0;
    }

    // ── Task Generation ──
    /// @notice Request Oracle to pick a task from candidates.
    /// @param prompt The prompt with candidate tasks for Oracle to choose from.
    /// @param numChoices Number of candidate tasks.
    /// @param prizeBnb Prize for this round in wei.
    function requestGenerateTask(string calldata prompt, uint8 numChoices, uint256 prizeBnb) external auth {
        if (_lastReqId != 0) revert RequestPending();

        currentRound++;
        tasks[currentRound] = Task({
            round: currentRound,
            selectedIndex: 0,
            prizeBnb: prizeBnb,
            createdAt: 0,
            judgedAt: 0,
            winner: address(0),
            winnerIndex: 0,
            paid: false,
            generateReqId: 0,
            judgeReqId: 0
        });

        IFlapAIProvider p = IFlapAIProvider(_getFlapAIProvider());
        uint256 fee = p.getModel(MODEL_ID).price;
        require(address(this).balance >= fee, "need oracle fee");

        uint256 reqId = p.reason{value: fee}(MODEL_ID, prompt, numChoices);
        _lastReqId = reqId;

        tasks[currentRound].generateReqId = reqId;
        requests[reqId] = OracleRequest(ReqType.GENERATE_TASK, currentRound, numChoices, uint64(block.timestamp));

        emit TaskGenerateRequested(currentRound, reqId, numChoices);
    }

    // ── Judging ──
    /// @notice Set submissions for current round, then request Oracle to judge.
    /// @param _submissions Array of submitter wallet addresses.
    /// @param prompt The prompt with all submissions for Oracle to judge.
    function requestJudge(address[] calldata _submissions, string calldata prompt) external auth {
        if (_lastReqId != 0) revert RequestPending();
        if (_submissions.length == 0) revert NoSubmissions();
        require(_submissions.length <= 5, "max 5 submissions");

        uint256 r = currentRound;
        require(tasks[r].createdAt > 0, "task not generated yet");

        // Store submissions
        delete submissions[r];
        for (uint256 i = 0; i < _submissions.length; i++) {
            submissions[r].push(_submissions[i]);
        }

        IFlapAIProvider p = IFlapAIProvider(_getFlapAIProvider());
        uint256 fee = p.getModel(MODEL_ID).price;
        require(address(this).balance >= fee, "need oracle fee");

        uint8 numChoices = uint8(_submissions.length);
        uint256 reqId = p.reason{value: fee}(MODEL_ID, prompt, numChoices);
        _lastReqId = reqId;

        requests[reqId] = OracleRequest(ReqType.JUDGE, r, numChoices, uint64(block.timestamp));

        emit JudgeRequested(r, reqId, numChoices);
    }

    // ── Views ──
    function getTask(uint256 r) external view returns (Task memory) { return tasks[r]; }
    function getSubmissions(uint256 r) external view returns (address[] memory) { return submissions[r]; }
    function isRequestPending() external view returns (bool) { return _lastReqId != 0; }

    // ── Admin ──
    function setTreasury(address t) external auth { treasury = t; }
    function transferOwnership(address o) external auth { require(o != address(0)); owner = o; }
    function emergencyWithdraw(address payable to) external auth {
        (bool ok,) = to.call{value: address(this).balance}(""); require(ok);
    }

    // ── Fund contract for Oracle fees + prizes ──
    receive() external payable {}
}
