package com.modstore.service;

import com.modstore.model.Transaction;
import com.modstore.model.User;
import com.modstore.model.UserPlan;
import com.modstore.repository.TransactionRepository;
import com.modstore.repository.UserPlanRepository;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** Allocation arithmetic within WalletService's existing transaction and wallet lock. */
final class MembershipLedger {
    private final TransactionRepository transactions;
    private final UserPlanRepository periods;
    MembershipLedger(TransactionRepository transactions, UserPlanRepository periods) {
        this.transactions = transactions; this.periods = periods;
    }

    record Allocation(BigDecimal cashDelta, String json) {}

    private List<Transaction> lots(User user) {
        return transactions.findByUserAndTransactionTypeOrderByExpiresAtAscIdAsc(user, "membership_allowance");
    }

    boolean hasContracts(User user) {
        return !lots(user).isEmpty() || periods.findByUserAndActiveTrue(user).stream()
                .anyMatch(row -> row.getMembershipContractJson() != null && !row.getMembershipContractJson().isBlank());
    }

    void refresh(User user, LocalDateTime now) {
        List<UserPlan> active = periods.findByUserAndActiveTrue(user);
        for (Transaction grant : lots(user)) {
            Map<String, Object> evidence = MembershipContract.object(grant.getAllocationJson());
            String order = String.valueOf(evidence.get("source_order_id"));
            boolean valid = active.stream().anyMatch(row -> row.isActive() && order.equals(row.getSourceOrderId()));
            if (!valid || grant.getExpiresAt() == null || !grant.getExpiresAt().isAfter(now)) close(grant, now);
        }
        for (UserPlan row : active) {
            Map<String, Object> contract = MembershipContract.parse(row.getMembershipContractJson());
            if (contract != null && (row.getPlan() == null || row.getUser() == null
                    || !user.getId().equals(row.getUser().getId())
                    || MembershipContract.integer(contract, "user_id") != user.getId()
                    || !row.getPlan().getId().equals(contract.get("plan_id")))) {
                throw new IllegalStateException("membership period owner or plan mismatch");
            }
            if (contract == null || row.getStartedAt() == null || row.getExpiresAt() == null
                    || row.getStartedAt().isAfter(now) || !row.getExpiresAt().isAfter(now)) continue;
            if (row.getSourceOrderId() == null || row.getSourceOrderId().isBlank()) {
                throw new IllegalStateException("membership period source missing");
            }
            String key = "member:grant:" + user.getId() + ":" + row.getSourceOrderId();
            BigDecimal amount = BigDecimal.valueOf(MembershipContract.integer(contract, "monthly_price_cents") * 2, 2);
            Transaction existing = transactions.findByIdempotencyKey(key).orElse(null);
            if (existing != null) {
                if (existing.getUser() == null || !user.getId().equals(existing.getUser().getId())
                        || !"membership_allowance".equals(existing.getTransactionType())
                        || !"membership".equals(existing.getCreditSource()) || amount.compareTo(existing.getAmount()) != 0) {
                    throw new IllegalStateException("membership allowance identity conflict");
                }
                continue;
            }
            Transaction grant = entry(user, amount, "membership_allowance", key,
                    Map.of("source_order_id", row.getSourceOrderId(), "contract", contract));
            grant.setRemainingAmount(amount); grant.setExpiresAt(row.getExpiresAt());
            transactions.saveAndFlush(grant);
        }
    }

    BigDecimal available(User user, LocalDateTime now) {
        refresh(user, now);
        return lots(user).stream().filter(grant -> grant.getExpiresAt() != null && grant.getExpiresAt().isAfter(now))
                .map(grant -> nonnegative(grant.getRemainingAmount())).reduce(BigDecimal.ZERO, BigDecimal::add);
    }

    void revoke(User user, String order, LocalDateTime now) {
        transactions.findByIdempotencyKey("member:grant:" + user.getId() + ":" + order).ifPresent(grant -> {
            if (grant.getUser() == null || !user.getId().equals(grant.getUser().getId())) throw new IllegalStateException("membership owner mismatch");
            close(grant, now);
        });
    }

    private void close(Transaction grant, LocalDateTime now) {
        String key = "member:close:" + grant.getId();
        if (transactions.findByIdempotencyKey(key).isPresent()) return;
        BigDecimal remaining = nonnegative(grant.getRemainingAmount());
        grant.setRemainingAmount(BigDecimal.ZERO);
        if (grant.getExpiresAt() == null || grant.getExpiresAt().isAfter(now)) grant.setExpiresAt(now);
        transactions.save(grant);
        transactions.save(entry(grant.getUser(), remaining.negate(), "membership_revoke", key,
                Map.of("grant_id", grant.getId())));
    }

    Allocation consume(User user, BigDecimal amount, BigDecimal cash, LocalDateTime now) {
        if (cash.add(available(user, now)).compareTo(amount) < 0) throw new IllegalArgumentException("余额不足");
        BigDecimal outstanding = amount;
        List<Map<String, Object>> allocations = new ArrayList<>();
        for (Transaction grant : lots(user)) {
            if (grant.getExpiresAt() == null || !grant.getExpiresAt().isAfter(now)) continue;
            BigDecimal take = outstanding.min(nonnegative(grant.getRemainingAmount()));
            if (take.signum() <= 0) continue;
            grant.setRemainingAmount(grant.getRemainingAmount().subtract(take)); transactions.save(grant);
            allocations.add(Map.of("id", grant.getId(), "amount", take.toPlainString()));
            outstanding = outstanding.subtract(take);
        }
        return new Allocation(outstanding.negate(), MembershipContract.encode(Map.of("cash", outstanding.toPlainString(), "grants", allocations)));
    }

    Allocation release(User user, String holdNo, BigDecimal amount, LocalDateTime now) {
        List<Transaction> origins = transactions.findByUserAndOrderNoOrderByCreatedAtDesc(user, holdNo).stream()
                .filter(row -> "ai_preauth".equals(row.getTransactionType()) && "mixed".equals(row.getCreditSource())).toList();
        if (origins.isEmpty()) return new Allocation(amount, "{}"); // pre-migration cash-only reservation
        if (origins.size() != 1) throw new IllegalStateException("AI allocation source is ambiguous");
        Transaction original = origins.get(0);
        BigDecimal remaining = nonnegative(original.getRemainingAmount());
        if (remaining.compareTo(amount) < 0) throw new IllegalStateException("AI release exceeds original reservation");
        Map<String, Object> source = MembershipContract.object(original.getAllocationJson());
        List<Map<String, Object>> pieces = new ArrayList<>();
        Map<String, Object> cashPiece = new HashMap<>(); cashPiece.put("id", null); cashPiece.put("amount", source.get("cash")); pieces.add(cashPiece);
        Object rawGrants = source.get("grants");
        if (!(rawGrants instanceof List<?> list)) throw new IllegalStateException("AI allocation invalid");
        List<Map<String, Object>> grants = new ArrayList<>();
        for (Object raw : list) {
            if (!(raw instanceof Map<?, ?> map)) throw new IllegalStateException("AI allocation invalid");
            Map<String, Object> piece = new HashMap<>(); piece.put("id", map.get("id")); piece.put("amount", map.get("amount")); grants.add(piece);
        }
        Collections.reverse(grants); pieces.addAll(grants);
        BigDecimal skip = original.getAmount().negate().subtract(remaining), left = amount, cash = BigDecimal.ZERO, expired = BigDecimal.ZERO;
        for (Map<String, Object> piece : pieces) {
            BigDecimal eligible = new BigDecimal(String.valueOf(piece.get("amount")));
            BigDecimal ignored = skip.min(eligible); skip = skip.subtract(ignored);
            BigDecimal take = left.min(eligible.subtract(ignored));
            if (take.signum() <= 0) continue;
            if (piece.get("id") == null) cash = cash.add(take);
            else {
                long id = ((Number) piece.get("id")).longValue();
                Transaction grant = transactions.findById(id).orElseThrow(() -> new IllegalStateException("AI allocation source missing"));
                if (grant.getUser() == null || !user.getId().equals(grant.getUser().getId())
                        || !"membership_allowance".equals(grant.getTransactionType())
                        || !"membership".equals(grant.getCreditSource())) throw new IllegalStateException("AI allocation owner mismatch");
                if (grant.getExpiresAt() != null && grant.getExpiresAt().isAfter(now)) {
                    BigDecimal restored = nonnegative(grant.getRemainingAmount()).add(take);
                    if (restored.compareTo(grant.getAmount()) > 0) throw new IllegalStateException("AI release exceeds original grant");
                    grant.setRemainingAmount(restored); transactions.save(grant);
                } else expired = expired.add(take);
            }
            left = left.subtract(take);
        }
        if (left.signum() != 0) throw new IllegalStateException("AI allocation does not reconcile");
        original.setRemainingAmount(remaining.subtract(amount)); transactions.save(original);
        return new Allocation(cash, MembershipContract.encode(Map.of("debit_id", original.getId(), "expired", expired.toPlainString())));
    }

    private static Transaction entry(User user, BigDecimal amount, String type, String key, Map<String, Object> allocation) {
        Transaction row = new Transaction(); row.setUser(user); row.setAmount(amount); row.setTransactionType(type);
        row.setCreditSource("membership"); row.setIdempotencyKey(key); row.setStatus("completed");
        row.setDescription("Membership allowance by original source"); row.setAllocationJson(MembershipContract.encode(allocation));
        return row;
    }

    private static BigDecimal nonnegative(BigDecimal value) {
        if (value == null) return BigDecimal.ZERO;
        if (value.signum() < 0) throw new IllegalStateException("negative membership allocation");
        return value;
    }
}
