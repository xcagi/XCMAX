package com.modstore.repository;

import com.modstore.model.Wallet;
import com.modstore.model.User;
import jakarta.persistence.LockModeType;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Lock;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.stereotype.Repository;

import java.util.Optional;

@Repository
public interface WalletRepository extends JpaRepository<Wallet, Long> {
    Optional<Wallet> findByUser(User user);
    Optional<Wallet> findByUserId(Long userId);

    /** All wallet writers take the owner before the wallet, including FK/XP writes. */
    @Modifying
    @Query("UPDATE User u SET u.accountState = u.accountState WHERE u.id = ?1")
    void lockOwner(Long userId);

    @Lock(LockModeType.PESSIMISTIC_WRITE)
    @Query("SELECT w FROM Wallet w WHERE w.user.id = ?1")
    Optional<Wallet> findByUserIdForUpdate(Long userId);
}
